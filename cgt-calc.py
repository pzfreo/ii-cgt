import pandas as pd
import numpy as np
import re
import argparse
import sys
import os

def solve_cgt(input_file, country='UK', filter_year=None):
    # ---------------------------------------------------------
    # 1. SETUP & LOADING
    # ---------------------------------------------------------
    if not os.path.exists(input_file):
        print(f"Error: File '{input_file}' not found.")
        return

    print(f"Reading data from: {input_file}...")
    print(f"Mode: {country} Tax Rules")
    if filter_year:
        print(f"Filtering for Tax Year starting in: {filter_year}")
    
    # Read CSV (handle BOM and whitespace in headers)
    df = pd.read_csv(input_file)
    df.columns = [c.strip().replace('\ufeff', '') for c in df.columns]

    # ---------------------------------------------------------
    # 2. DATA CLEANING
    # ---------------------------------------------------------
    def clean_currency(val):
        if pd.isna(val): return 0.0
        if isinstance(val, (int, float)): return float(val)
        val = str(val).replace('£', '').replace(',', '').strip()
        if val == '' or val.lower() == 'nan': return 0.0
        return float(val)

    cols_to_clean = ['Debit', 'Credit', 'Price']
    for col in cols_to_clean:
        if col in df.columns:
            df[f'{col}_Clean'] = df[col].apply(clean_currency)
        else:
            df[f'{col}_Clean'] = 0.0

    df['Quantity'] = pd.to_numeric(df['Quantity'], errors='coerce')
    df['Date'] = pd.to_datetime(df['Date'], dayfirst=True, errors='coerce')

    # Identify Transaction Type
    trades = df.dropna(subset=['Quantity']).copy()
    trades['Type'] = trades.apply(lambda row: 'Buy' if row['Debit_Clean'] > 0 else ('Sell' if row['Credit_Clean'] > 0 else 'Unknown'), axis=1)
    
    # Calculate Total Value (Implicitly handles FX if columns are GBP)
    trades['Total_Value'] = trades.apply(lambda row: row['Debit_Clean'] if row['Type'] == 'Buy' else row['Credit_Clean'], axis=1)

    # Clean Asset Names
    def clean_asset_name(desc):
        base = re.split(r' Del | Bal ', str(desc))[0]
        base = re.sub(r'^\d+(\.\d+)?\s+', '', base)
        return base.strip()

    trades['Asset_Clean'] = trades['Description'].apply(clean_asset_name)

    # Flag Exempt Assets
    def is_exempt(name):
        name_upper = str(name).upper()
        # Common exempt assets
        return any(x in name_upper for x in ['TREASURY', 'T-BILL', 'GILT', 'UK GOVERNMENT'])

    trades['Is_Exempt'] = trades['Asset_Clean'].apply(is_exempt)
    trades = trades.sort_values(by='Date')

    # ---------------------------------------------------------
    # 3. DATE & TAX YEAR HELPERS
    # ---------------------------------------------------------
    def get_tax_year(date, country_code):
        if pd.isna(date): return "Unknown"
        year = date.year
        
        if country_code.upper() == 'US':
            # US: Jan 1 - Dec 31
            return str(year)
        else:
            # UK: April 6 - April 5
            if date.month < 4 or (date.month == 4 and date.day < 6):
                return f"{year-1}/{year}"
            return f"{year}/{year+1}"

    # ---------------------------------------------------------
    # 4. MATCHING LOGIC
    # ---------------------------------------------------------
    cgt_report = []
    
    all_txs = trades.to_dict('records')
    assets = set(t['Asset_Clean'] for t in all_txs)

    for asset in assets:
        asset_txs = [t for t in all_txs if t['Asset_Clean'] == asset]
        asset_txs.sort(key=lambda x: x['Date'])
        
        # Initialize 'Remaining_Qty' for Buys
        for tx in asset_txs:
            if tx['Type'] == 'Buy':
                tx['Remaining_Qty'] = tx['Quantity']

        # Process Sells
        sells = [t for t in asset_txs if t['Type'] == 'Sell']
        
        for sell in sells:
            sell_date = sell['Date']
            remaining_sell_qty = sell['Quantity']
            sell_proceeds = sell['Total_Value']
            
            cost_basis = 0.0
            match_notes = []
            acq_dates = []
            
            # helper to consume a buy
            def consume_buy(buy, qty_needed, method_note):
                nonlocal cost_basis, remaining_sell_qty
                
                match_qty = min(qty_needed, buy['Remaining_Qty'])
                
                # Pro-rated Cost
                chunk_cost = (match_qty / buy['Quantity']) * buy['Total_Value']
                
                cost_basis += chunk_cost
                remaining_sell_qty -= match_qty
                buy['Remaining_Qty'] -= match_qty
                
                # Record details
                acq_dates.append(buy['Date'].strftime('%d/%m/%Y'))
                if method_note not in match_notes:
                    match_notes.append(method_note)
                elif "Pool" not in method_note and f"{method_note}..." not in match_notes:
                     # Avoid spamming notes for FIFO multiple matches
                     match_notes.append(f"{method_note}...")

            # =====================================================
            # LOGIC BRANCH: UK vs US
            # =====================================================
            
            if country.upper() == 'UK':
                # --- UK RULE 1: SAME DAY ---
                # Match buys on the exact same date
                same_day_buys = [b for b in asset_txs if b['Type'] == 'Buy' and 
                                 b['Date'] == sell_date and b['Remaining_Qty'] > 0]
                
                for buy in same_day_buys:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, "Same Day")

                # --- UK RULE 2: BED AND BREAKFAST (Next 30 Days) ---
                # Match buys in (Sell Date < Buy Date <= Sell Date + 30)
                future_buys = [b for b in asset_txs if b['Type'] == 'Buy' and 
                               b['Date'] > sell_date and 
                               (b['Date'] - sell_date).days <= 30 and
                               b['Remaining_Qty'] > 0]
                future_buys.sort(key=lambda x: x['Date']) # Earliest first
                
                for buy in future_buys:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, f"Matched 30-day Buy ({buy['Date'].strftime('%d/%m/%Y')})")

                # --- UK RULE 3: SECTION 104 POOL ---
                # Weighted Average of all PRIOR buys
                if remaining_sell_qty > 1e-9:
                    pool_candidates = [b for b in asset_txs if b['Type'] == 'Buy' and 
                                       b['Date'] < sell_date and # Strictly before (Same Day handled above)
                                       b['Remaining_Qty'] > 0]
                    
                    current_pool_qty = sum(b['Remaining_Qty'] for b in pool_candidates)
                    current_pool_cost = sum((b['Remaining_Qty'] / b['Quantity']) * b['Total_Value'] for b in pool_candidates)
                    
                    if current_pool_qty > 0:
                        match_qty = min(remaining_sell_qty, current_pool_qty)
                        avg_cost = current_pool_cost / current_pool_qty
                        
                        chunk_cost = match_qty * avg_cost
                        cost_basis += chunk_cost
                        remaining_sell_qty -= match_qty
                        
                        # Reduce pool candidates (FIFO reduction to keep state clean)
                        qty_to_remove = match_qty
                        for b in pool_candidates:
                            if qty_to_remove <= 1e-9: break
                            take = min(b['Remaining_Qty'], qty_to_remove)
                            b['Remaining_Qty'] -= take
                            qty_to_remove -= take
                        
                        acq_dates.append("Section 104 Pool")
                        match_notes.append("Matched S104 Pool")
                    else:
                        match_notes.append("MISSING COST BASIS")
                        acq_dates.append("Unknown")

            else:
                # =================================================
                # US MODE: FIFO (First-In, First-Out)
                # =================================================
                # 1. Gather all buys ON or BEFORE sell date
                # 2. Sort by Date Ascending (Oldest First)
                # 3. Consume strictly in order
                
                fifo_candidates = [b for b in asset_txs if b['Type'] == 'Buy' and 
                                   b['Date'] <= sell_date and 
                                   b['Remaining_Qty'] > 0]
                
                # Sort: Date ascending, then by sequence in file (preserve original order for same-day)
                fifo_candidates.sort(key=lambda x: x['Date'])
                
                for buy in fifo_candidates:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, f"FIFO ({buy['Date'].strftime('%d/%m/%Y')})")
                
                if remaining_sell_qty > 1e-9:
                    match_notes.append("MISSING COST BASIS")
                    acq_dates.append("Unknown")

            # Final Record
            gain_loss = sell_proceeds - cost_basis
            
            # Clean up notes
            notes_str = "; ".join(sorted(list(set(match_notes)), key=match_notes.index)) # preserve order, dedup
            acq_str = "; ".join(sorted(list(set(acq_dates))))

            cgt_report.append({
                'Disposal Date': sell_date,
                'Acquisition Date': acq_str,
                'Tax Year': get_tax_year(sell_date, country),
                'Asset': asset,
                'Quantity': sell['Quantity'],
                'Proceeds': sell_proceeds,
                'Cost Basis': cost_basis,
                'Gain/Loss': gain_loss,
                'Calculation Method': notes_str,
                'Likely Exempt': sell['Is_Exempt']
            })

    # ---------------------------------------------------------
    # 5. OUTPUT GENERATION
    # ---------------------------------------------------------
    results_df = pd.DataFrame(cgt_report)
    
    if results_df.empty:
        print("No sales transactions found.")
        return

    # Filter by Year if requested
    if filter_year:
        target_year_str = str(filter_year)
        target_label = f"{target_year_str}/{int(target_year_str)+1}" if country.upper() == 'UK' else target_year_str
        results_df = results_df[results_df['Tax Year'] == target_label]
        
        if results_df.empty:
            print(f"No transactions found for tax year: {target_label}")
            return

    # Generate Filename Range
    unique_years = sorted(results_df['Tax Year'].unique())
    if len(unique_years) > 0:
        start_label = unique_years[0]
        end_label = unique_years[-1]

        if country.upper() == 'UK':
            s_y = start_label.split('/')[0]
            e_y = end_label.split('/')[1]
            range_str = f"{s_y}-{e_y}"
        else:
            if start_label == end_label:
                range_str = str(start_label)
            else:
                range_str = f"{start_label}-{end_label}"
    else:
        range_str = "Empty"

    file_detail = f"cgt_detail_{country}_{range_str}.csv"
    file_summary = f"cgt_summary_{country}_{range_str}.csv"

    # Create Summary
    taxable_df = results_df[~results_df['Likely Exempt']].copy()
    
    summary_cols = ['Proceeds', 'Cost Basis', 'Gain/Loss']
    summary_df = taxable_df.groupby('Tax Year')[summary_cols].sum().reset_index()
    summary_df = summary_df.sort_values('Tax Year')
    
    # Format & Save
    results_df = results_df.sort_values(by=['Tax Year', 'Disposal Date'])
    results_df['Disposal Date'] = results_df['Disposal Date'].dt.strftime('%d/%m/%Y')
    
    for col in ['Proceeds', 'Cost Basis', 'Gain/Loss']:
        results_df[col] = results_df[col].round(2)
        summary_df[col] = summary_df[col].round(2)

    cols_detail = ['Disposal Date', 'Acquisition Date', 'Tax Year', 'Asset', 'Quantity', 
                   'Proceeds', 'Cost Basis', 'Gain/Loss', 'Likely Exempt', 'Calculation Method']
    
    results_df[cols_detail].to_csv(file_detail, index=False)
    summary_df.to_csv(file_summary, index=False)
    
    # Print Confirmation
    print("\n" + "="*60)
    print(f" TAX RETURN AGGREGATES ({country} Rules)")
    print(f" Coverage: {range_str}")
    print("="*60)
    if summary_df.empty:
        print("No taxable gains/losses in this period.")
    else:
        print(summary_df.to_string(index=False))
    print("="*60)
    print(f"\nSaved Files:")
    print(f"1. {file_detail}  (Detail for attachments)")
    print(f"2. {file_summary}  (Aggregates for tax form)")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Calculate Capital Gains Tax (CGT) from Interactive Investor CSV.",
        epilog="""Examples:
  python cgt_calculator.py                        # All years, UK Rules (Pooling)
  python cgt_calculator.py -y 2023                # 2023/2024 Tax Year only
  python cgt_calculator.py --country US           # All years, US Rules (FIFO)
  python cgt_calculator.py --country US -y 2023   # 2023 Calendar Year only
""",
        formatter_class=argparse.RawTextHelpFormatter
    )
    
    parser.add_argument('--input', type=str, default='ii.csv', help='Input CSV filename')
    parser.add_argument('--country', type=str, default='UK', choices=['UK', 'US'], help='Tax regime (UK or US)')
    parser.add_argument('-y', '--year', type=int, help='Specific Tax Year start (e.g. 2023)')
    
    if 'ipykernel' in sys.modules:
        args = parser.parse_args([])
    else:
        args = parser.parse_args()

    solve_cgt(args.input, args.country, args.year)