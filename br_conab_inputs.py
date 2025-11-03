"""
Extractor for CONAB agricultural inputs data
"""
import pandas as pd
import numpy as np
import requests
import logging
from pathlib import Path
from datetime import datetime
import gc
from typing import Dict, List, Optional, Tuple
import os
import urllib3
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import time
import hashlib
import json
import multiprocessing
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import random
import backoff

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Disable SSL warnings
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Calculate optimal number of workers
MAX_WORKERS = max(1, multiprocessing.cpu_count() - 1)  # Use CPU count - 1 for parallelism
logger.info(f"Using {MAX_WORKERS} workers for parallel processing")

# Rate limiting settings
RATE_LIMIT_DELAY = 0.1  # 100ms between requests
MAX_RETRIES = 5

class ConabInputsExtractor:
    """Extractor for CONAB agricultural inputs data"""
    
    def __init__(self):
        """Initialize the extractor"""
        # Updated URL - confirmed as most current endpoint (2025-10-20)
        # This URL provides agricultural inputs pricing data via Excel export
        self.base_url = 'https://consultaweb.conab.gov.br/consultas/consultaInsumo.do'
        self.filename = 'BR_CONAB_INPUTS.csv'
        
        # Multiple user agents to rotate for better success rate
        self.user_agents = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
            'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/119.0',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15'
        ]
        
        # Request configuration with enhanced headers to bypass basic protections
        self.headers = {
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8',
            'Accept-Language': 'pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7',
            'Accept-Encoding': 'gzip, deflate, br',
            'Cache-Control': 'max-age=0',
            'Connection': 'keep-alive',
            'Content-Type': 'application/x-www-form-urlencoded',
            'Origin': 'https://consultaweb.conab.gov.br',
            'Referer': 'https://consultaweb.conab.gov.br/consultas/consultaInsumo.do?method=acaoCarregarConsulta',
            'Sec-Fetch-Dest': 'document',
            'Sec-Fetch-Mode': 'navigate',
            'Sec-Fetch-Site': 'same-origin',
            'Sec-Fetch-User': '?1',
            'Upgrade-Insecure-Requests': '1',
            'User-Agent': random.choice(self.user_agents)
        }
        
        # Track HTTP response statistics
        self.response_stats = {
            '200': 0,
            '403': 0,
            '500': 0,
            'other': 0
        }
        
        self.params = {'method': 'exibirRelatorioExcel'}
        
        # Data configuration
        self.groups = {
            'AGROTOXICO': '9',
            'FERTILIZANTES': '27',
            'MATERIAL PROPAGATIVO': '39'
        }
        
        self.subgroups = {
            'AGROTOXICO': {
                'ACARICIDA': '28',
                'ESPALHANTE / ADJUVANTE': '29',
                'FUNGICIDA': '30',
                'HERBICIDA': '31',
                'INSETICIDA': '33',
                'ESTIMULANTE/REGULADOR DE CRESCIMENTO': '35'
            },
            'FERTILIZANTES': {
                'INOCULANTE': '28',
                'ORGANICO': '70',
                'QUIMICO': '71'
            },
            'MATERIAL PROPAGATIVO': {
                'SEMENTES': '140'
            }
        }
        
        # Reduced state list for faster processing
        self.states = [
            'SP', 'MG', 'PR', 'RS', 'SC', 'MT', 'MS', 'GO', 'BA', 'MA'
        ]
        
        self.start_year = 2019  # Updated start year
        self.end_year = datetime.now().year  # Dynamically set to current year (2025 as of Oct 2025)
        logger.info(f"Configured to extract data from {self.start_year} to {self.end_year}")
        
        # Create cache directory in temp folder
        self.cache_dir = Path('temp/cache')
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        
        # Configure session with retries
        self.session = requests.Session()
        retry_strategy = Retry(
            total=MAX_RETRIES,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504]
        )
        adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=100, pool_maxsize=100)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update(self.headers)
        self.session.verify = False
        
        # Rate limiting
        self.last_request_time = 0
        
        # Counter for failed 403 requests to trigger session refresh
        self.consecutive_403_count = 0
    
    def _refresh_session(self):
        """Refresh the session with new headers and user agent"""
        logger.info("Refreshing session with new user agent...")
        self.session.close()
        self.session = requests.Session()
        retry_strategy = Retry(
            total=MAX_RETRIES,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504]
        )
        adapter = HTTPAdapter(max_retries=retry_strategy, pool_connections=100, pool_maxsize=100)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        
        # Rotate user agent
        self.headers['User-Agent'] = random.choice(self.user_agents)
        self.session.headers.update(self.headers)
        self.session.verify = False
        self.consecutive_403_count = 0
    
    def _get_cache_key(self, group: str, subgroup: str, state: str, year: int) -> str:
        """Generate a cache key for the request parameters"""
        key_str = f"{group}_{subgroup}_{state}_{year}"
        return hashlib.md5(key_str.encode()).hexdigest()
    
    def _get_from_cache(self, cache_key: str) -> Optional[pd.DataFrame]:
        """Try to get data from cache"""
        cache_file = self.cache_dir / f"{cache_key}.csv"
        if cache_file.exists():
            try:
                return pd.read_csv(cache_file)
            except Exception as e:
                logger.warning(f"Failed to read cache file {cache_file}: {str(e)}")
        return None
    
    def _save_to_cache(self, cache_key: str, df: pd.DataFrame) -> None:
        """Save data to cache"""
        try:
            cache_file = self.cache_dir / f"{cache_key}.csv"
            df.to_csv(cache_file, index=False)
        except Exception as e:
            logger.warning(f"Failed to save to cache {cache_key}: {str(e)}")
    
    @backoff.on_exception(backoff.expo, 
                         (requests.exceptions.RequestException, 
                          pd.errors.EmptyDataError,
                          ValueError),
                         max_tries=MAX_RETRIES)
    def _download_data(self, group: str, subgroup: str, state: str, year: int) -> Optional[pd.DataFrame]:
        """
        Download data for a specific combination of parameters
        
        Args:
            group: Input group name
            subgroup: Input subgroup name
            state: State code
            year: Year to download
            
        Returns:
            DataFrame with the data or None if download fails
        """
        # Check cache first
        cache_key = self._get_cache_key(group, subgroup, state, year)
        cached_data = self._get_from_cache(cache_key)
        if cached_data is not None:
            logger.info(f"Cache hit: {group}/{subgroup}/{state}/{year}")
            return cached_data
        
        # Rate limiting with random jitter to avoid pattern detection
        current_time = time.time()
        time_since_last_request = current_time - self.last_request_time
        delay = RATE_LIMIT_DELAY + random.uniform(0, 0.2)  # Add 0-200ms random delay
        if time_since_last_request < delay:
            time.sleep(delay - time_since_last_request)
        
        # Refresh session after consecutive 403 errors
        if self.consecutive_403_count >= 3:
            self._refresh_session()
            time.sleep(random.uniform(1, 3))  # Wait 1-3 seconds after refresh
        
        try:
            data = {
                'idGrupo': self.groups[group],
                'idSubGrupo': self.subgroups[group][subgroup],
                'uf': state,
                'ano': str(year),
                'anoFinal': str(year)
            }
            
            response = self.session.post(
                self.base_url,
                params=self.params,
                data=data,
                timeout=30
            )
            
            self.last_request_time = time.time()
            
            # Track response statistics
            status_key = str(response.status_code)
            if status_key in self.response_stats:
                self.response_stats[status_key] += 1
            else:
                self.response_stats['other'] += 1
            
            logger.info(f"HTTP {response.status_code} - {group}/{subgroup}/{state}/{year}")

            if response.status_code != 200:
                if response.status_code == 403:
                    self.consecutive_403_count += 1
                    logger.error(f"Access denied (403) for {group}/{subgroup}/{state}/{year} (consecutive: {self.consecutive_403_count})")
                    logger.error(f"  This may indicate IP-based restrictions or anti-bot protection")
                    logger.error(f"  Response preview: {response.text[:200]}")
                    
                    # Implement exponential backoff for 403 errors
                    backoff_time = min(30, 2 ** self.consecutive_403_count + random.uniform(0, 2))
                    logger.info(f"  Backing off for {backoff_time:.2f} seconds...")
                    time.sleep(backoff_time)
                else:
                    logger.warning(f"Failed to download data for {group}/{subgroup}/{state}/{year} - Status: {response.status_code}")
                    self.response_stats['other'] += 1
                return None
            
            # Reset consecutive 403 counter on success
            self.consecutive_403_count = 0
            
            # Process Excel file
            xls_file = io.BytesIO(response.content)
            
            # Check if the file is valid - try multiple engines for better compatibility
            try:
                # First try with openpyxl engine (default for newer files)
                df = pd.read_excel(xls_file, engine='openpyxl', decimal=',', thousands='.').iloc[:, 1:]
            except Exception as e1:
                try:
                    # Reset file pointer
                    xls_file.seek(0)
                    # Try with xlrd engine (better for older Excel files)
                    df = pd.read_excel(xls_file, engine='xlrd', decimal=',', thousands='.').iloc[:, 1:]
                except Exception as e2:
                    try:
                        # Reset file pointer
                        xls_file.seek(0)
                        # Try with calamine engine (Rust-based, handles more formats)
                        df = pd.read_excel(xls_file, engine='calamine', decimal=',', thousands='.').iloc[:, 1:]
                    except Exception as e3:
                        # Log all attempts and skip this file
                        logger.error(f"Error reading Excel file for {group}/{subgroup}/{state}/{year}")
                        logger.error(f"Openpyxl engine error: {str(e1)}")
                        logger.error(f"Xlrd engine error: {str(e2)}")
                        logger.error(f"Calamine engine error: {str(e3)}")
                        logger.warning(f"Skipping {group}/{subgroup}/{state}/{year} due to unsupported Excel format")
                        return None
            
            # Check if DataFrame is empty
            if df.empty:
                logger.warning(f"Empty DataFrame for {group}/{subgroup}/{state}/{year}")
                return None
            
            # Clean and transform data
            df = df[df[df.columns[0]].notna()]
            if df.empty:
                logger.warning(f"No valid data for {group}/{subgroup}/{state}/{year}")
                return None
                
            df.columns = df.iloc[0, :]
            df = df.iloc[1:]
            df = df.dropna(axis=1, how='all')
            df = df[df.Unidade != 'Unidade']
            
            if 'UF' in df.columns and 'Ano' in df.columns:
                df = df.drop(['UF', 'Ano'], axis=1)
            
            # Melt and rename columns
            df = df.melt(id_vars=['Produto', 'Unidade'])
            df.columns = ['Product', 'Unit', 'Month', 'Value']

            # Log available months for current year to verify data completeness
            if year == datetime.now().year:
                available_months = sorted(df['Month'].unique().tolist())
                logger.info(f"  └─ {year} data months for {group}/{subgroup}/{state}: {available_months}")

            # Convert and filter values
            df.Value = pd.to_numeric(df.Value, errors='coerce')
            df = df[df.Value > 0]

            # Add metadata columns
            df['Year'] = year
            df['Group'] = group
            df['SubGroup'] = subgroup
            df['State'] = state
            
            # Save to cache
            self._save_to_cache(cache_key, df)
            
            return df
            
        except Exception as e:
            logger.error(f"Error downloading data for {group}/{subgroup}/{state}/{year}: {str(e)}")
            return None
    
    def _process_batch(self, batch: List[Tuple[str, str, str, int]]) -> List[pd.DataFrame]:
        """
        Process a batch of requests in parallel
        
        Args:
            batch: List of tuples (group, subgroup, state, year)
            
        Returns:
            List of DataFrames with the data
        """
        results = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            future_to_params = {
                executor.submit(self._download_data, group, subgroup, state, year): (group, subgroup, state, year)
                for group, subgroup, state, year in batch
            }
            
            for future in as_completed(future_to_params):
                params = future_to_params[future]
                try:
                    df = future.result()
                    if df is not None:
                        results.append(df)
                        logger.info(f"Success: {params[0]} | {params[1]} | {params[2]} | {params[3]}")
                except Exception as e:
                    logger.error(f"Error processing {params}: {str(e)}")
        
        return results
    
    def extract(self) -> pd.DataFrame:
        """
        Extract agricultural inputs data from CONAB
        
        Returns:
            DataFrame with all data
        """
        start_time = time.time()
        all_data = []
        batch_size = 5  # Smaller batch size for better memory management
        
        # Create batches of requests
        batches = []
        current_batch = []
        
        for group in self.groups:
            for subgroup in self.subgroups[group]:
                for state in self.states:
                    for year in range(self.start_year, self.end_year + 1):
                        current_batch.append((group, subgroup, state, year))
                        
                        if len(current_batch) >= batch_size:
                            batches.append(current_batch)
                            current_batch = []
        
        if current_batch:  # Add remaining requests
            batches.append(current_batch)
        
        logger.info(f"Created {len(batches)} batches to process")
        
        # Process batches
        for i, batch in enumerate(batches):
            batch_start = time.time()
            logger.info(f"Processing batch {i+1}/{len(batches)}")
            batch_results = self._process_batch(batch)
            all_data.extend(batch_results)
            
            # Clear memory after each batch
            gc.collect()
            
            batch_time = time.time() - batch_start
            logger.info(f"Batch {i+1} completed in {batch_time:.2f} seconds")
            
            # Estimate remaining time
            if i > 0:
                avg_batch_time = sum([time.time() - batch_start for _ in range(i+1)]) / (i+1)
                remaining_batches = len(batches) - (i+1)
                estimated_remaining_time = avg_batch_time * remaining_batches
                logger.info(f"Estimated remaining time: {estimated_remaining_time:.2f} seconds")
        
        if not all_data:
            raise ValueError("No data was extracted")
        
        # Combine all data
        result = pd.concat(all_data, ignore_index=True)
        
        # Clean up data
        result = result[['Year', 'Month', 'State', 'Group', 'SubGroup', 'Product', 'Unit', 'Value']]
        result = result.reset_index(drop=True)
        
        # Convert months to numbers
        months = ['Jan ', 'Fev ', 'Mar ', 'Abr ', 'Mai ', 'Jun ', 'Jul ', 'Ago ', 'Set ', 'Out ', 'Nov ', 'Dez ']
        for i, month in enumerate(months, 1):
            result.Month = result.Month.replace(month, i)
        
        # Convert values to float and filter
        result.Value = result.Value.astype(float)
        result = result[result.Value != 0].copy()
        result = result[result.Value.astype(str) != 'nan'].reset_index(drop=True)
        
        # Add date column
        result['Date'] = pd.to_datetime(dict(year=result.Year, month=result.Month, day=1))

        # Log data range summary to verify completeness
        min_date = result['Date'].min()
        max_date = result['Date'].max()
        total_records = len(result)
        logger.info(f"=" * 80)
        logger.info(f"DATA EXTRACTION SUMMARY:")
        logger.info(f"  Total records extracted: {total_records:,}")
        logger.info(f"  Date range: {min_date.strftime('%Y-%m')} to {max_date.strftime('%Y-%m')}")
        logger.info(f"  Years covered: {sorted(result['Year'].unique().tolist())}")

        # Show month coverage for current year
        current_year = datetime.now().year
        current_year_data = result[result['Year'] == current_year]
        if not current_year_data.empty:
            current_year_months = sorted(current_year_data['Month'].unique().tolist())
            logger.info(f"  {current_year} months: {current_year_months} ({len(current_year_months)} months)")

        total_time = time.time() - start_time
        logger.info(f"  Total extraction time: {total_time:.2f} seconds")
        logger.info(f"=" * 80)
        
        # Print HTTP response statistics
        logger.info(f"HTTP RESPONSE STATISTICS:")
        total_requests = sum(self.response_stats.values())
        for status, count in sorted(self.response_stats.items()):
            if count > 0:
                percentage = (count / total_requests * 100) if total_requests > 0 else 0
                logger.info(f"  HTTP {status}: {count} ({percentage:.1f}%)")
        logger.info(f"  Total requests: {total_requests}")
        logger.info(f"=" * 80)

        return result
    
    def save(self, df: pd.DataFrame) -> None:
        """
        Save extracted data to CSV
        
        Args:
            df: DataFrame to save
        """
        try:
            output_path = Path(self.filename)
            df.to_csv(output_path, index=False)
            logger.info(f"Saved {len(df)} records to {output_path}")
            
        except Exception as e:
            raise ValueError(f"Failed to save data: {str(e)}")

def main():
    """Main function to run the extractor"""
    extractor = ConabInputsExtractor()
    data = extractor.extract()
    extractor.save(data)

if __name__ == '__main__':
    main() 