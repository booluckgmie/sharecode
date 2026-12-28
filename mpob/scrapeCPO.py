import requests
from bs4 import BeautifulSoup
import pandas as pd
from datetime import datetime
import os
import re

def scrape_today(year):
    url = f"https://bepi.mpob.gov.my/admin2/price_local_daily_view_cpo_msia.php?more=Y&jenis=1Y&tahun={year}"
    response = requests.get(url)
    soup = BeautifulSoup(response.content, "html.parser")

    table = soup.find("tbody")
    if table is None:
        raise SystemExit(f"MPOB page had no price table (HTTP {response.status_code}, "
                         f"{len(response.content)} bytes) - site down or layout changed")
    rows = table.find_all("tr")

    months = []
    for row in rows:
        if row.find_all("td") and "Date" in row.get_text():
            months = [td.get_text(strip=True) for td in row.find_all("td")[1:]]
            break

    data = []
    for row in rows:
        cols = row.find_all("td")
        if len(cols) == 13 and cols[0].get_text(strip=True).isdigit():
            day = cols[0].get_text(strip=True).zfill(2)
            for i, value_td in enumerate(cols[1:], start=0):
                value = value_td.get_text(strip=True).replace(",", "")
                if value not in ['-', '']:
                    record = {
                        "year": year,
                        "month": months[i],
                        "day": day,
                        "price": value
                    }
                    data.append(record)

    df = pd.DataFrame(data)
    df["date"] = pd.to_datetime(
        df["day"] + " " + df["month"] + " " + df["year"].astype(str),
        errors='coerce', dayfirst=True
    )
    df = df.dropna(subset=["date"])
    df["price"] = df["price"].apply(clean_price)
    df = df.dropna(subset=["price"])
    return df[["date", "price"]]

def clean_price(value):
    """Cleans price string and converts to float or keeps PH/NT"""
    if value in ["PH", "NT"]:
        return value
    cleaned = re.sub(r"[^\d.]", "", value)
    try:
        return float(cleaned)
    except ValueError:
        return None

def prices_are_equal(price1, price2):
    """Compare two prices, handling different data types properly"""
    return str(price1) == str(price2)

def update_csv():
    year = datetime.now().year
    df_scraped = scrape_today(year)
    csv_file = "cpo_daily_prices.csv"

    if os.path.exists(csv_file):
        # object dtype: the price column mixes numbers with PH/NT, and pandas 3 would
        # otherwise read it as strict strings and refuse the float prices
        df_existing = pd.read_csv(csv_file, parse_dates=["date"], dtype={"price": object})
    else:
        df_existing = pd.DataFrame(columns=["date", "price"])

    df_existing.set_index("date", inplace=True)
    df_scraped.set_index("date", inplace=True)

    changes = []

    # Update existing rows
    common_dates = df_scraped.index.intersection(df_existing.index)
    for date in common_dates:
        new_price = df_scraped.loc[date, "price"]
        old_price = df_existing.loc[date, "price"]

        # Handle potential Series from .loc
        if isinstance(new_price, pd.Series):
            new_price = new_price.iloc[0]
        if isinstance(old_price, pd.Series):
            old_price = old_price.iloc[0]

        if not prices_are_equal(old_price, new_price):
            df_existing.loc[date, "price"] = new_price
            changes.append((date.date(), old_price, new_price))

    # Add new rows
    new_dates = df_scraped.index.difference(df_existing.index)
    for date in new_dates:
        new_price = df_scraped.loc[date, "price"]
        if isinstance(new_price, pd.Series):
            new_price = new_price.iloc[0]
        df_existing.loc[date] = new_price
        changes.append((date.date(), None, new_price))

    df_existing.sort_index().reset_index().to_csv(csv_file, index=False)

    if changes:
        for date, old, new in changes:
            print(f"{date} updated: {old} → {new}")
    else:
        print("No changes detected.")

if __name__ == "__main__":
    update_csv()
