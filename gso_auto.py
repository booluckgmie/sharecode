import pandas as pd
import requests
from datetime import datetime
import os
import json
import sys
import time
from urllib3.exceptions import MaxRetryError, ConnectionError
from requests.exceptions import RequestException

try:
    # Specify the URL and data
    url = "https://www.gso.org.my/SystemData/CurrentGen.aspx/GetChartDataSource"
    data = {
        "Fromdate": datetime.now().strftime('%d/%m/%Y'),
        "Todate": datetime.now().strftime('%d/%m/%Y')
    }
    
    page_url = "https://www.gso.org.my/SystemData/CurrentGen.aspx"
    browser_headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept-Language": "en-US,en;q=0.9",
    }
    # The chart endpoint is an ASP.NET page method: send it what the page itself sends
    api_headers = {
        **browser_headers,
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://www.gso.org.my",
        "Referer": page_url,
    }

    def fetch(session):
        """Open the page first (picks up its cookies), then call the chart endpoint."""
        session.get(page_url, headers={**browser_headers, "Accept": "text/html"}, timeout=60)
        return session.post(url, data=json.dumps(data), headers=api_headers, timeout=60)

    # Since 24 Nov 2026 GSO answers plain requests from GitHub runners with HTTP 403.
    # Try a browser-like session first, then cloudscraper (handles Cloudflare-style checks).
    clients = [("requests", requests.Session)]
    try:
        import cloudscraper
        clients.append(("cloudscraper", lambda: cloudscraper.create_scraper(
            browser={"browser": "chrome", "platform": "windows", "mobile": False})))
    except ImportError:
        pass

    response = None
    for name, make_session in clients:
        for attempt in range(1, 3):
            try:
                response = fetch(make_session())
            except RequestException as e:
                print(f"{name} attempt {attempt}: request error: {e}")
                response = None
            else:
                print(f"{name} attempt {attempt}: HTTP {response.status_code}")
                if response.status_code == 200:
                    break
            time.sleep(15)
        if response is not None and response.status_code == 200:
            break

    if response is None:
        print("Error: no response from GSO")
        sys.exit(1)

    # Check the response status
    if response.status_code == 200:
        # Extract and process data; show what came back if the format changed
        try:
            chartobjdata_list = json.loads(json.loads(response.text)["d"])
        except (ValueError, KeyError, TypeError) as e:
            print(f"Error: unexpected response format ({e}). "
                  f"Content-Type: {response.headers.get('Content-Type')}. "
                  f"First 500 chars: {response.text[:500]!r}")
            sys.exit(1)
        if not chartobjdata_list:
            print(f"Error: GSO returned no rows for {data['Fromdate']}")
            sys.exit(1)
        flattened_data = [
            {
                "datetime": entry["DT"],
                "Coal": entry["Coal"],
                "Gas": entry["Gas"],
                "CoGen": entry["CoGen"],
                "Oil": entry["Oil"],
                "Hydro": entry["Hydro"],
                "Solar": entry["Solar"]
            } for entry in chartobjdata_list
        ]
        
        # Convert flattened data to DataFrame
        df = pd.DataFrame(flattened_data)
        df['datetime'] = pd.to_datetime(df['datetime'])
        
        # Split "datetime" into "date" and "time" columns
        df['date'] = df['datetime'].dt.date
        df['time'] = df['datetime'].dt.time
        
        # Select specific columns
        df = df.loc[:, ['date', 'time', 'Coal', 'Gas', 'CoGen', 'Oil', 'Hydro', 'Solar']]
        
        # Save data to CSV
        data_dir = 'data_gso'
        os.makedirs(data_dir, exist_ok=True)
        file_date = datetime.today()
        file_name = file_date.strftime('%Y-%m-%d.csv')
        file_path = os.path.join(data_dir, file_name)
        
        has_changes = False
        
        if os.path.exists(file_path):
            existing_data = pd.read_csv(file_path, header=0)
            original_len = len(existing_data)
            combined_data = pd.concat([existing_data, df], ignore_index=True)
            combined_data = combined_data.drop_duplicates()
            
            # Check if new data was actually added
            if len(combined_data) > original_len:
                combined_data.to_csv(file_path, index=False)
                print(f'Data has been appended to {file_path}')
                has_changes = True
            else:
                print(f'No new data to append to {file_path}')
        else:
            df.to_csv(file_path, index=False)
            print(f'Data has been saved to {file_path}')
            has_changes = True
        
        # Exit with code 0 if no changes (skip git commit without error)
        if not has_changes:
            sys.exit(0)
            
    else:
        print("Error: Unable to retrieve chart data. Status Code:", response.status_code)
        print("Server:", response.headers.get("Server"), "| First 500 chars:", repr(response.text[:500]))
        sys.exit(1)
        
except (RequestException, ConnectionError, MaxRetryError) as e:
    print(f"An error occurred: {e}")
    sys.exit(1)