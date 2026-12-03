#!/usr/bin/env python3
"""
OpenSanctions Senzing Format Data Ingestion Pipeline
Handles the actual Senzing JSON format from OpenSanctions
"""

import os
import sys
import json
import requests
import hashlib
import re
import tempfile
from itertools import islice
from datetime import datetime, date
from typing import Dict, List, Optional, Any
from postgrest.types import ReturnMethod
from supabase import create_client, Client
from dotenv import load_dotenv
import sys
import os
# Add project root to Python path to import from src/
project_root = os.path.dirname(os.path.dirname(__file__))
sys.path.insert(0, project_root)
from src.utils.logger import AMLLogger

class OpenSanctionsSenzingPipeline:
    """Pipeline to fetch and process OpenSanctions Senzing format data"""
    
    def __init__(self):
        """Initialize the pipeline"""
        load_dotenv()
        self.logger = AMLLogger.get_logger('senzing_pipeline', 'sanctions')
        
        # Supabase setup
        supabase_url = os.getenv('SUPABASE_URL')
        supabase_key = os.getenv('SUPABASE_ANON_KEY')
        
        if not supabase_url or not supabase_key:
            raise Exception("Supabase credentials not found in environment")
            
        self.supabase = create_client(supabase_url, supabase_key)
        self.logger.info("✅ Supabase client initialized")
        
        # OpenSanctions configuration
        self.base_url = "https://data.opensanctions.org/datasets"
        self.dataset_name = "sanctions"
        self.format = "senzing.json"
        
        # Senzing record type mappings to our entity types
        self.record_type_mapping = {
            'PERSON': 'person',
            'ORGANIZATION': 'organization',
            'COMPANY': 'company',
            'ADDRESS': 'address',
            'VESSEL': 'vessel',
            'AIRCRAFT': 'aircraft'
        }
        
    def get_latest_dataset_url(self) -> str:
        """Get the URL of the current OpenSanctions dataset"""
        return f"{self.base_url}/latest/{self.dataset_name}/{self.format}"

    def fetch_to_file(self, url: str, out) -> int:
        """Stream the dataset, writing one transformed row per line to `out`.

        The dataset is ~70 MB, so it is never held in memory as a whole.
        Returns the number of rows written.
        """
        self.logger.info(f"🔄 Fetching OpenSanctions Senzing data from: {url}")
        read = written = 0

        with requests.get(url, timeout=120, stream=True) as response:
            response.raise_for_status()
            for line in response.iter_lines(chunk_size=65536):
                if not line:
                    continue
                read += 1
                row = self.transform_senzing_entity(json.loads(line))
                if row:
                    out.write(json.dumps(row) + '\n')
                    written += 1

        self.logger.info(f"✅ Fetched {read:,} entities, {written:,} usable")
        return written

    def normalize_name_for_matching(self, name: str) -> str:
        """Normalize name for exact matching"""
        if not name:
            return ""
            
        # Convert to lowercase
        normalized = name.lower()
        
        # Remove common prefixes/suffixes
        prefixes = ['mr.', 'mrs.', 'ms.', 'dr.', 'prof.', 'sir', 'lady', 'llc', 'inc', 'ltd', 'corp']
        suffixes = ['jr.', 'sr.', 'iii', 'iv', 'phd', 'md', 'llc', 'inc', 'ltd', 'corp']
        
        words = normalized.split()
        filtered_words = []
        
        for word in words:
            word = word.strip('.,\"')
            if word not in prefixes and word not in suffixes:
                filtered_words.append(word)
        
        # Remove extra spaces and special characters
        normalized = ' '.join(filtered_words)
        normalized = re.sub(r'[^\w\s]', ' ', normalized)
        normalized = re.sub(r'\s+', ' ', normalized).strip()
        
        return normalized
    
    def extract_names_from_senzing(self, entity: Dict) -> Dict[str, Any]:
        """Extract the primary name and normalized name variations"""
        primary_name = ""
        search_names = {}  # dict keeps order and removes duplicates

        for feature in entity.get('FEATURES', []):
            name = feature.get('NAME_FULL') or feature.get('NAME_ORG')
            if not name:
                continue
            if feature.get('NAME_TYPE') == 'PRIMARY' and not primary_name:
                primary_name = name
            normalized = self.normalize_name_for_matching(name)
            if normalized:
                search_names[normalized] = True

        return {
            'primary_name': primary_name,
            'search_names': list(search_names)[:20]  # Limit to 20 variations
        }

    def extract_identifiers_from_senzing(self, entity: Dict) -> Dict[str, Any]:
        """Extract identifiers from Senzing format"""
        identifiers = {
            'passport_numbers': [],
            'national_ids': [],
            'tax_numbers': [],
            'registration_numbers': [],
            'crypto_addresses': [],
            'vessel_imo': None,
            'aircraft_tail': None
        }

        for feature in entity.get('FEATURES', []):
            if feature.get('PASSPORT_NUMBER'):
                identifiers['passport_numbers'].append(feature['PASSPORT_NUMBER'])
            elif feature.get('TAX_ID_NUMBER'):
                identifiers['tax_numbers'].append(feature['TAX_ID_NUMBER'])
            elif feature.get('NATIONAL_ID_NUMBER'):
                is_registration = feature.get('NATIONAL_ID_TYPE') == 'REGISTRATION_NUMBER'
                key = 'registration_numbers' if is_registration else 'national_ids'
                identifiers[key].append(feature['NATIONAL_ID_NUMBER'])
            elif feature.get('IMO_NUMBER'):
                identifiers['vessel_imo'] = feature['IMO_NUMBER']

        return identifiers

    def extract_countries_from_senzing(self, entity: Dict) -> List[str]:
        """Extract ISO 2-letter country codes from Senzing format"""
        keys = ('NATIONALITY', 'CITIZENSHIP', 'COUNTRY_OF_ASSOCIATION', 'REGISTRATION_COUNTRY')
        return sorted({
            feature[key].lower()
            for feature in entity.get('FEATURES', [])
            for key in keys
            if len(feature.get(key, '')) == 2
        })

    def calculate_risk_level_senzing(self, entity: Dict) -> str:
        """Calculate risk level based on Senzing entity characteristics"""
        risks = entity.get('RISKS', [])
        data_source = entity.get('DATA_SOURCE', '')
        
        # Check for high-risk indicators
        high_risk_sources = ['OFAC', 'UN_SANCTIONS', 'EU_SANCTIONS']
        if any(source in data_source.upper() for source in high_risk_sources):
            return 'CRITICAL'
        
        # Check risk entries
        for risk_entry in risks:
            risk_type = risk_entry.get('RISK_TYPE', '').upper()
            
            if risk_type in ['SANCTIONS', 'TERRORISM', 'CRIME']:
                return 'CRITICAL'
            elif risk_type in ['PEP', 'ADVERSE_MEDIA']:
                return 'HIGH'
            elif risk_type in ['WARNING', 'INVESTIGATION']:
                return 'MEDIUM'
        
        return 'HIGH'  # Default for sanctions list
    
    def transform_senzing_entity(self, entity: Dict) -> Optional[Dict]:
        """Transform Senzing entity to AML schema format"""
        try:
            # Basic validation
            record_id = entity.get('RECORD_ID')
            features = entity.get('FEATURES', [])
            record_type = next((f['RECORD_TYPE'] for f in features if 'RECORD_TYPE' in f), None)
            
            if not record_id:
                return None
            if len(record_id) > 100:  # entity_id column limit
                record_id = hashlib.sha256(record_id.encode()).hexdigest()
            
            # Untyped records are people or companies, except securities (which have an ISIN)
            if not record_type and any('ISIN_NUMBER' in f for f in features):
                return None
            
            # Map record type
            entity_type = self.record_type_mapping.get(record_type, 'unknown') if record_type else 'entity'
            if entity_type == 'unknown':
                self.logger.warning(f"⚠️ Unknown record type: {record_type}")
                return None
            
            # Extract names
            names_data = self.extract_names_from_senzing(entity)
            if not names_data['primary_name']:
                return None  # Skip entities without primary name
            
            # Extract identifiers
            identifiers = self.extract_identifiers_from_senzing(entity)
            
            # Extract countries
            countries = self.extract_countries_from_senzing(entity)
            
            # Calculate risk level
            risk_level = self.calculate_risk_level_senzing(entity)
            
            # Parse last change date
            last_change_str = entity.get('LAST_CHANGE', '')
            try:
                if last_change_str:
                    # Parse ISO format: 2025-05-28T12:22:03
                    last_updated = datetime.fromisoformat(last_change_str.replace('Z', '')).date()
                else:
                    last_updated = date.today()
            except ValueError:
                last_updated = date.today()
            
            return {
                'entity_id': record_id,
                'entity_type': entity_type,
                'primary_name': names_data['primary_name'],
                'normalized_name': self.normalize_name_for_matching(names_data['primary_name']),
                'search_names': names_data['search_names'],
                'passport_numbers': identifiers['passport_numbers'],
                'national_ids': identifiers['national_ids'],
                'tax_numbers': identifiers['tax_numbers'],
                'registration_numbers': identifiers['registration_numbers'],
                'crypto_addresses': identifiers['crypto_addresses'],
                'vessel_imo': identifiers['vessel_imo'],
                'aircraft_tail': identifiers['aircraft_tail'],
                'countries': countries,
                'risk_level': risk_level,
                'is_active': True,
                'data_sources': [entity.get('DATA_SOURCE', 'OPEN_SANCTIONS')],
                'last_updated': last_updated.isoformat()
            }
            
        except Exception as e:
            self.logger.error(f"❌ Error transforming entity {entity.get('RECORD_ID', 'unknown')}: {e}")
            return None
    
    def count_existing(self) -> int:
        """Number of entities currently in the database"""
        result = self.supabase.table('sanctions_entities').select('id', count='exact').limit(1).execute()
        return result.count or 0

    def upsert_from_file(self, rows, batch_size: int = 500) -> set:
        """Insert or update every row in the file. Returns the entity IDs that were saved."""
        saved = set()
        while True:
            batch = [json.loads(line) for line in islice(rows, batch_size)]
            if not batch:
                return saved
            self.supabase.table('sanctions_entities').upsert(
                batch, on_conflict='entity_id', returning=ReturnMethod.minimal
            ).execute()
            saved.update(row['entity_id'] for row in batch)
            if len(saved) % 10000 == 0:
                self.logger.info(f"📊 Saved {len(saved):,} entities")

    def delete_stale(self, current_ids: set) -> int:
        """Delete entities that are no longer in the dataset"""
        stale, last_id = [], 0
        while True:
            page = self.supabase.table('sanctions_entities').select('id,entity_id')\
                .gt('id', last_id).order('id').limit(1000).execute().data
            if not page:
                break
            stale.extend(row['id'] for row in page if row['entity_id'] not in current_ids)
            last_id = page[-1]['id']

        for i in range(0, len(stale), 200):
            self.supabase.table('sanctions_entities').delete(returning=ReturnMethod.minimal)\
                .in_('id', stale[i:i + 200]).execute()
        return len(stale)

    def run_pipeline(self) -> bool:
        """Refresh the sanctions list.

        Old entries are only deleted after all new ones are saved, so a failure
        at any point leaves a usable list in place.
        """
        self.logger.info("🚀 Starting OpenSanctions Senzing AML Pipeline")
        
        try:
            with tempfile.TemporaryFile('w+', encoding='utf-8') as rows:
                new_count = self.fetch_to_file(self.get_latest_dataset_url(), rows)
                
                # A sudden drop means the download or its format is broken
                existing = self.count_existing()
                if new_count == 0 or new_count < existing * 0.5:
                    self.logger.error(f"❌ Only {new_count:,} usable entities (currently {existing:,}); keeping existing data")
                    return False
                
                rows.seek(0)
                saved_ids = self.upsert_from_file(rows)
            
            removed = self.delete_stale(saved_ids)
            self.logger.info(f"🎉 Sanctions refresh complete: {len(saved_ids):,} saved, {removed:,} outdated removed")
            return True
                
        except Exception as e:
            self.logger.error(f"❌ Pipeline failed: {e}")
            return False

def main():
    """Main entry point"""
    try:
        pipeline = OpenSanctionsSenzingPipeline()
        success = pipeline.run_pipeline()
        
        if success:
            print("🎉 OpenSanctions Senzing AML Pipeline completed successfully!")
            return 0
        else:
            print("❌ Pipeline failed")
            return 1
            
    except Exception as e:
        print(f"❌ Pipeline initialization failed: {e}")
        return 1

if __name__ == '__main__':
    sys.exit(main())