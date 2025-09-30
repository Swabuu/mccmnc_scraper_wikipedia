#!/usr/bin/env python3
# -*- coding: utf-8 -*-

# MCC/MNC world scraper — Country fix (2025-09-30)

import os, re, time, sys, argparse, unicodedata
from typing import List, Optional
import requests
from bs4 import BeautifulSoup
import pandas as pd

REGION_URLS = [
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_2xx_(Europe)",
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_3xx_(North_America)",
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_4xx_(Asia)",
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_5xx_(Oceania)",
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_6xx_(Africa)",
    "https://en.wikipedia.org/wiki/Mobile_network_codes_in_ITU_region_7xx_(South_America)",
    # include 0xx Test networks & 901/9xx International
    "https://en.wikipedia.org/wiki/Mobile_country_code",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

def clean_text(s: object) -> str:
    if s is None:
        return ""
    s = str(s)
    s = re.sub(r"\s*\[[^\]]*\]", "", s)  # strip [12] refs
    s = s.replace("\xa0", " ")
    s = unicodedata.normalize("NFKC", s)
    return s.strip()

def norm_col(c: str) -> str:
    c = clean_text(c).lower()
    c = re.sub(r"[^a-z0-9]+", "", c)
    return c

def fetch(url: str, session: Optional[requests.Session]=None, delay: float=0.5) -> str:
    s = session or requests.Session()
    for i in range(5):
        r = s.get(url, headers={"User-Agent": UA, "Accept-Language": "en"}, timeout=30)
        if r.status_code in (429,) or r.status_code >= 500:
            time.sleep(min(5, delay * (i+1)))
            continue
        r.raise_for_status()
        time.sleep(delay)
        return r.text
    r.raise_for_status()
    return ""

def page_title(soup: BeautifulSoup, fallback: str) -> str:
    t = soup.find("title")
    return clean_text(t.get_text()) if t else fallback

def slugify(s: str) -> str:
    s = s.split("/")[-1]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_").lower()

def detect_region_hint(url: str) -> str:
    if "_2xx_" in url: return "2xx-Europe"
    if "_3xx_" in url: return "3xx-NorthAmerica"
    if "_4xx_" in url: return "4xx-Asia"
    if "_5xx_" in url: return "5xx-Oceania"
    if "_6xx_" in url: return "6xx-Africa"
    if "_7xx_" in url: return "7xx-SouthAmerica"
    if "Mobile_country_code" in url: return "0xx/9xx-Misc"
    return "unknown"

# --- country/ISO resolution helpers ---

COUNTRY_LIKE_COLS = ("country", "countryterritory", "territory", "area", "region")

def parse_country_iso_from_heading(text: str) -> tuple[Optional[str], Optional[str]]:
    """
    Accepts wide variants:
      'Iceland – IS'
      'Côte d’Ivoire - CI'
      'Hong Kong – HK (China)'
      'Bolivia – BO (Plurinational State of)'
    """
    t = clean_text(text)
    # grab trailing ISO-2 if present
    m = re.search(r"\b([A-Z]{2})\b", t)
    iso = m.group(1) if m else None
    # country name = text before first dash/en-dash if any, else whole heading without ISO
    parts = re.split(r"\s*[–-]\s*", t, maxsplit=1)
    country = parts[0].strip() if parts else t
    # strip trailing section letters like '### A' or empty
    if len(country) <= 2:
        country = None
    return (country, iso)

def nearest_country_iso_for_table(table_tag) -> tuple[Optional[str], Optional[str]]:
    """
    Find the closest previous h2/h3/h4 that actually looks like a country heading.
    Walk back through headings until we parse something meaningful.
    """
    h = table_tag.find_previous(["h4", "h3", "h2"])
    tries = 0
    while h is not None and tries < 8:
        ctry, iso = parse_country_iso_from_heading(h.get_text(" ", strip=True))
        # Great if we got a nontrivial country (len > 2); ISO optional
        if ctry and len(ctry) > 2:
            return ctry, iso
        h = h.find_previous(["h4", "h3", "h2"])
        tries += 1
    return None, None

def tables_with_mcc_mnc(html_table: str) -> List[pd.DataFrame]:
    """Return DataFrames that contain both MCC and MNC columns."""
    out: List[pd.DataFrame] = []
    try:
        dfs = pd.read_html(html_table, flavor="lxml", header=0)
    except ValueError:
        return out
    for df in dfs:
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = [" ".join([clean_text(str(x)) for x in col if x]) for col in df.columns]
        df.columns = [clean_text(c) for c in df.columns]
        cols_norm = [norm_col(c) for c in df.columns]
        if "mcc" in cols_norm and "mnc" in cols_norm:
            for c in df.columns:
                df[c] = df[c].map(clean_text)
            df = df.replace({"": pd.NA}).dropna(how="all").reset_index(drop=True)
            if not df.empty:
                out.append(df)
    return out

def ensure_dirs(base: str):
    os.makedirs(base, exist_ok=True)
    os.makedirs(os.path.join(base, "pages"), exist_ok=True)

def main():
    ap = argparse.ArgumentParser(description="Scrape all MCC/MNC tables (with Country).")
    ap.add_argument("--outdir", default="./out")
    ap.add_argument("--delay", type=float, default=0.5)
    args = ap.parse_args()

    ensure_dirs(args.outdir)
    sess = requests.Session()

    all_frames: List[pd.DataFrame] = []

    for url in REGION_URLS:
        html = fetch(url, session=sess, delay=args.delay)
        soup = BeautifulSoup(html, "lxml")
        title = page_title(soup, url)
        region_hint = detect_region_hint(url)
        content = soup.select_one("#mw-content-text .mw-parser-output") or soup

        # grab ALL tables under content; nested containers are fine
        raw_tables = content.find_all("table")

        kept = 0
        for t in raw_tables:
            for df in tables_with_mcc_mnc(str(t)):
                df_out = df.copy()

                # normalize MCC/MNC columns
                colmap = {c: norm_col(c) for c in df_out.columns}
                mcc_col = next((c for c in df_out.columns if colmap[c] == "mcc"), None)
                mnc_col = next((c for c in df_out.columns if colmap[c] == "mnc"), None)
                df_out.rename(columns={mcc_col: "MCC_raw", mnc_col: "MNC_raw"}, inplace=True)

                def fix_mcc(x: str) -> str:
                    m = re.search(r"\b(\d{3})\b", x or "")
                    return m.group(1) if m else (x or "")
                def fix_mnc(x: str) -> str:
                    if not x: return ""
                    m = re.search(r"\b(\d{1,3})\b", x)
                    if not m: return x
                    d = m.group(1)
                    return d.zfill(2) if len(d) <= 2 else d

                df_out["MCC"] = df_out["MCC_raw"].map(fix_mcc)
                df_out["MNC"] = df_out["MNC_raw"].map(fix_mnc)

                # --- Country resolution ---
                # 1) nearest heading
                head_country, head_iso = nearest_country_iso_for_table(t)

                # 2) fallback: find a country-like column in the table itself
                country_col = None
                for c in df_out.columns:
                    nc = norm_col(c)
                    if any(nc.startswith(k) for k in COUNTRY_LIKE_COLS):
                        country_col = c
                        break

                # build/patch Country column
                if "Country" in df_out.columns:
                    # fill missing with heading
                    if head_country:
                        df_out["Country"] = df_out["Country"].replace({pd.NA: None}).fillna(head_country)
                elif country_col:
                    df_out["Country"] = df_out[country_col]
                    if head_country and df_out["Country"].isna().all():
                        df_out["Country"] = head_country
                else:
                    df_out["Country"] = head_country  # may be None for 0xx/901 lists

                # ISO (two-letter) if available or present
                if "ISO" in df_out.columns:
                    if head_iso:
                        df_out["ISO"] = df_out["ISO"].replace({pd.NA: None}).fillna(head_iso)
                elif "Iso" in df_out.columns:
                    if head_iso:
                        df_out["Iso"] = df_out["Iso"].replace({pd.NA: None}).fillna(head_iso)
                else:
                    if head_iso:
                        df_out["ISO"] = head_iso

                # metadata
                df_out.insert(0, "source_url", url)
                df_out.insert(1, "page_title", title)
                df_out.insert(2, "region_hint", region_hint)

                # save per-table
                idx = sum(1 for _ in range(0))  # no-op
                outfile = os.path.join(args.outdir, "pages",
                                       f"{slugify(url)}.table{kept}.csv")
                df_out.to_csv(outfile, index=False, encoding="utf-8-sig")
                kept += 1
                all_frames.append(df_out)

        print(f"[{region_hint}] kept {kept} MCC/MNC tables from {url}")

    if not all_frames:
        print("No tables found.")
        sys.exit(2)

    big = pd.concat(all_frames, ignore_index=True)
    # mild de-dupe
    subset = [c for c in ["MCC","MNC","Country","Brand"] if c in big.columns]
    if subset:
        big = big.drop_duplicates(subset=subset, keep="first")

    ts = str(int(time.time()))
    outdir = args.outdir
    big.to_csv(os.path.join(outdir, f"{ts}_mccmnc_all.csv"), index=False, encoding="utf-8-sig")
    big.to_json(os.path.join(outdir, f"{ts}_mccmnc_all.json"), orient="records", force_ascii=False)
    try:
        big.to_excel(os.path.join(outdir, f"{ts}_mccmnc_all.xlsx"), index=False)
    except Exception:
        pass

    print(f"[OK] rows={len(big)}  -> {outdir}")

if __name__ == "__main__":
    pd.set_option("display.max_columns", 50)
    pd.set_option("display.width", 200)
    main()
