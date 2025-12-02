import pandas as pd
import numpy as np
import re
import argparse
import sys
import os

# Try importing reportlab for PDF generation
try:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import inch
    PDF_AVAILABLE = True
except ImportError:
    PDF_AVAILABLE = False

def create_pdf(filename, summary_df, detail_df, country, period):
    doc = SimpleDocTemplate(filename, pagesize=landscape(letter))
    elements = []
    styles = getSampleStyleSheet()
    
    # 1. Title
    title = Paragraph(f"Capital Gains Tax Report ({country} Rules)", styles['Title'])
    elements.append(title)
    elements.append(Paragraph(f"Period Covered: {period}", styles['Normal']))
    elements.append(Spacer(1, 0.2 * inch))

    # 2. Summary Section
    elements.append(Paragraph("<b>Tax Year Summary (Aggregates)</b>", styles['Heading2']))
    
    # Convert Summary DF to list of lists for Table
    # Format numbers for display
    sum_data = [summary_df.columns.to_list()]
    for _, row in summary_df.iterrows():
        r = []
        for val in row:
            if isinstance(val, (int, float)):
                r.append(f"{val:,.2f}")
            else:
                r.append(str(val))
        sum_data.append(r)

    # Create Summary Table
    t_sum = Table(sum_data, hAlign='LEFT')
    t_sum.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 1, colors.black),
    ]))
    elements.append(t_sum)
    elements.append(Spacer(1, 0.4 * inch))

    # 3. Detailed Section
    elements.append(Paragraph("<b>Transaction Details</b>", styles['Heading2']))
    
    # Select columns for PDF (drop some to fit width if needed, but Landscape helps)
    # We'll try to fit the main ones.
    cols_to_show = ['Disposal Date', 'Tax Year', 'Asset', 'Quantity', 'Proceeds', 'Cost Basis', 'Gain/Loss', 'Calculation Method']
    pdf_detail = detail_df[cols_to_show].copy()
    
    # Format numbers
    for col in ['Quantity', 'Proceeds', 'Cost Basis', 'Gain/Loss']:
        pdf_detail[col] = pdf_detail[col].apply(lambda x: f"{x:,.2f}")

    # Convert to list
    det_data = [pdf_detail.columns.to_list()] + pdf_detail.values.tolist()

    # Create Detail Table
    # We might need to adjust column widths manually or let reportlab guess
    # Calculation Method can be long, so we might want to wrap text or limit it?
    # For simplicity here, we let it flow.
    
    t_det = Table(det_data, repeatRows=1) # Repeat header on every page
    t_det.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.darkblue),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8), # Smaller font for details
        ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
    ]))
    
    elements.append(t_det)

    # Build PDF
    doc.build(elements)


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

    trades = df.dropna(subset=['Quantity']).copy()
    trades['Type'] = trades.apply(lambda row: 'Buy' if row['Debit_Clean'] > 0 else ('Sell' if row['Credit_Clean'] > 0 else 'Unknown'), axis=1)
    trades['Total_Value'] = trades.apply(lambda row: row['Debit_Clean'] if row['Type'] == 'Buy' else row['Credit_Clean'], axis=1)

    def clean_asset_name(desc):
        base = re.split(r' Del | Bal ', str(desc))[0]
        base = re.sub(r'^\d+(\.\d+)?\s+', '', base)
        return base.strip()

    trades['Asset_Clean'] = trades['Description'].apply(clean_asset_name)

    def is_exempt(name):
        name_upper = str(name).upper()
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
            return str(year)
        else:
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
        
        for tx in asset_txs:
            if tx['Type'] == 'Buy':
                tx['Remaining_Qty'] = tx['Quantity']

        sells = [t for t in asset_txs if t['Type'] == 'Sell']
        
        for sell in sells:
            sell_date = sell['Date']
            remaining_sell_qty = sell['Quantity']
            sell_proceeds = sell['Total_Value']
            
            cost_basis = 0.0
            match_notes = []
            acq_dates = []
            
            def consume_buy(buy, qty_needed, method_note):
                nonlocal cost_basis, remaining_sell_qty
                match_qty = min(qty_needed, buy['Remaining_Qty'])
                chunk_cost = (match_qty / buy['Quantity']) * buy['Total_Value']
                cost_basis += chunk_cost
                remaining_sell_qty -= match_qty
                buy['Remaining_Qty'] -= match_qty
                acq_dates.append(buy['Date'].strftime('%d/%m/%Y'))
                if method_note not in match_notes:
                    match_notes.append(method_note)
                elif "Pool" not in method_note and f"{method_note}..." not in match_notes:
                     match_notes.append(f"{method_note}...")

            # --- UK Logic ---
            if country.upper() == 'UK':
                # 1. Same Day
                same_day_buys = [b for b in asset_txs if b['Type'] == 'Buy' and b['Date'] == sell_date and b['Remaining_Qty'] > 0]
                for buy in same_day_buys:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, "Same Day")

                # 2. Bed & Breakfast (30 Days)
                future_buys = [b for b in asset_txs if b['Type'] == 'Buy' and b['Date'] > sell_date and (b['Date'] - sell_date).days <= 30 and b['Remaining_Qty'] > 0]
                future_buys.sort(key=lambda x: x['Date'])
                for buy in future_buys:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, f"Matched 30-day Buy ({buy['Date'].strftime('%d/%m/%Y')})")

                # 3. Section 104 Pool
                if remaining_sell_qty > 1e-9:
                    pool_candidates = [b for b in asset_txs if b['Type'] == 'Buy' and b['Date'] < sell_date and b['Remaining_Qty'] > 0]
                    current_pool_qty = sum(b['Remaining_Qty'] for b in pool_candidates)
                    current_pool_cost = sum((b['Remaining_Qty'] / b['Quantity']) * b['Total_Value'] for b in pool_candidates)
                    
                    if current_pool_qty > 0:
                        match_qty = min(remaining_sell_qty, current_pool_qty)
                        avg_cost = current_pool_cost / current_pool_qty
                        cost_basis += match_qty * avg_cost
                        remaining_sell_qty -= match_qty
                        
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

            # --- US Logic (FIFO) ---
            else:
                fifo_candidates = [b for b in asset_txs if b['Type'] == 'Buy' and b['Date'] <= sell_date and b['Remaining_Qty'] > 0]
                fifo_candidates.sort(key=lambda x: x['Date']) # Oldest first
                
                for buy in fifo_candidates:
                    if remaining_sell_qty <= 1e-9: break
                    consume_buy(buy, remaining_sell_qty, f"FIFO ({buy['Date'].strftime('%d/%m/%Y')})")
                
                if remaining_sell_qty > 1e-9:
                    match_notes.append("MISSING COST BASIS")
                    acq_dates.append("Unknown")

            cgt_report.append({
                'Disposal Date': sell_date,
                'Acquisition Date': "; ".join(sorted(list(set(acq_dates)))),
                'Tax Year': get_tax_year(sell_date, country),
                'Asset': asset,
                'Quantity': sell['Quantity'],
                'Proceeds': sell_proceeds,
                'Cost Basis': cost_basis,
                'Gain/Loss': sell_proceeds - cost_basis,
                'Calculation Method': "; ".join(match_notes),
                'Likely Exempt': sell['Is_Exempt']
            })

    # ---------------------------------------------------------
    # 5. OUTPUT GENERATION
    # ---------------------------------------------------------
    results_df = pd.DataFrame(cgt_report)
    if results_df.empty:
        print("No sales transactions found.")
        return

    if filter_year:
        target_year_str = str(filter_year)
        target_label = f"{target_year_str}/{int(target_year_str)+1}" if country.upper() == 'UK' else target_year_str
        results_df = results_df[results_df['Tax Year'] == target_label]
        if results_df.empty:
            print(f"No transactions found for tax year: {target_label}")
            return

    # Filename Range
    unique_years = sorted(results_df['Tax Year'].unique())
    range_str = "Empty"
    if len(unique_years) > 0:
        start_label, end_label = unique_years[0], unique_years[-1]
        if country.upper() == 'UK':
            range_str = f"{start_label.split('/')[0]}-{end_label.split('/')[1]}"
        else:
            range_str = str(start_label) if start_label == end_label else f"{start_label}-{end_label}"

    file_detail = f"cgt_detail_{country}_{range_str}.csv"
    file_summary = f"cgt_summary_{country}_{range_str}.csv"
    file_pdf = f"cgt_report_{country}_{range_str}.pdf"

    # Summary Data
    taxable_df = results_df[~results_df['Likely Exempt']].copy()
    summary_cols = ['Proceeds', 'Cost Basis', 'Gain/Loss']
    summary_df = taxable_df.groupby('Tax Year')[summary_cols].sum().reset_index()
    summary_df = summary_df.sort_values('Tax Year')
    
    # Formatting DFs
    results_df = results_df.sort_values(by=['Tax Year', 'Disposal Date'])
    results_df['Disposal Date'] = results_df['Disposal Date'].dt.strftime('%d/%m/%Y')
    
    # Save CSVs
    # Note: We save rounded values to CSV, but keep precision for logic if needed
    save_detail = results_df.copy()
    save_summary = summary_df.copy()
    
    for col in ['Proceeds', 'Cost Basis', 'Gain/Loss']:
        save_detail[col] = save_detail[col].round(2)
        save_summary[col] = save_summary[col].round(2)

    cols_detail = ['Disposal Date', 'Acquisition Date', 'Tax Year', 'Asset', 'Quantity', 
                   'Proceeds', 'Cost Basis', 'Gain/Loss', 'Likely Exempt', 'Calculation Method']
    
    save_detail[cols_detail].to_csv(file_detail, index=False)
    save_summary.to_csv(file_summary, index=False)
    
    # Print Confirmation
    print("\n" + "="*60)
    print(f" TAX RETURN AGGREGATES ({country} Rules)")
    print(f" Coverage: {range_str}")
    print("="*60)
    if summary_df.empty:
        print("No taxable gains/losses in this period.")
    else:
        print(save_summary.to_string(index=False))
    print("="*60)
    
    print(f"\nFiles Generated:")
    print(f"1. {file_detail}")
    print(f"2. {file_summary}")

    # Generate PDF if available
    if PDF_AVAILABLE:
        # Pass the unrounded (or nicely formatted) DFs to PDF generator
        create_pdf(file_pdf, save_summary, save_detail, country, range_str)
        print(f"3. {file_pdf} (PDF Report)")
    else:
        print("3. [PDF Skipped] Install 'reportlab' (pip install reportlab) to generate PDF reports.")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Calculate Capital Gains Tax (CGT) from Interactive Investor CSV.",
        epilog="Examples:\n  python cgt_calculator.py\n  python cgt_calculator.py -y 2023",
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