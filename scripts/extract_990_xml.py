"""Build the 990 CSV from local IRS e-file XML folders.

Local counterpart of "Step 03 - Data Extraction.ipynb", reading XML files from disk (every *.xml under
the input folder and its subfolders) instead of from Google Cloud Storage. Columns and formatting follow
the 990_data.csv analysis extract (December 2026), which differs from Step 03 in a few fields:

- business_name: name line 1 and line 2 joined with a space
- address, city, state, zip: from the US address, or from the foreign address
  (province, or country code when there is none; postal code)
- states_where_form_990_filed: states in filing order, joined with "; "
- prog_srvc_accom_acty_other_grp_desc: every other-program description, joined with " | "
- other_expenses_group_desc: every other-expense description, joined with "; "
- principal_office_salary: Part VII reportable compensation of the person named as the return's
  business officer (matched by name, ignoring case); blank if that person is not listed

Only returns with Form 990 data (ReturnTypeCd 990) are written, one row per filing;
990-EZ, 990-PF and 990-T filings are counted and skipped.

Usage:
    python scripts/extract_990_xml.py INPUT_FOLDER OUTPUT_CSV [--workers N] [--limit N]
"""
import argparse
import csv
import os
import sys
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from xml.etree import ElementTree as ET

COLUMNS = [
    "ein", "return_timestamp", "tax_period_end_date", "business_name", "address", "city", "state", "zip",
    "phone", "business_officer_name", "business_officer_title", "website", "formation_year", "mission",
    "voting_members_count", "total_employee_count", "total_volunteer_count", "revenue_from_grants",
    "revenue_from_program_services", "revenue_from_investment", "revenue_from_other", "total_revenue",
    "expenses_for_grants", "expenses_for_members", "expenses_for_employees",
    "expenses_for_professional_fundraising", "expenses_for_other", "total_expenses", "principal_office_salary",
    "states_where_form_990_filed", "states_where_form_990_filed_count", "description",
    "prog_srvc_accom_acty_2_grp_desc", "prog_srvc_accom_acty_3_grp_desc", "prog_srvc_accom_acty_other_grp_desc",
    "mission_desc", "other_expenses_group_desc",
]

# Form 990 element (directly under IRS990) for each simple column, as in Step 03
IRS990_FIELDS = {
    "website": "WebsiteAddressTxt",
    "formation_year": "FormationYr",
    "mission": "ActivityOrMissionDesc",
    "voting_members_count": "VotingMembersGoverningBodyCnt",
    "total_employee_count": "TotalEmployeeCnt",
    "total_volunteer_count": "TotalVolunteersCnt",
    "revenue_from_grants": "CYContributionsGrantsAmt",
    "revenue_from_program_services": "CYProgramServiceRevenueAmt",
    "revenue_from_investment": "CYInvestmentIncomeAmt",
    "revenue_from_other": "CYOtherRevenueAmt",
    "total_revenue": "CYTotalRevenueAmt",
    "expenses_for_grants": "CYGrantsAndSimilarPaidAmt",
    "expenses_for_members": "CYBenefitsPaidToMembersAmt",
    "expenses_for_employees": "CYSalariesCompEmpBnftPaidAmt",
    "expenses_for_professional_fundraising": "CYTotalProfFndrsngExpnsAmt",
    "expenses_for_other": "CYOtherExpensesAmt",
    "total_expenses": "CYTotalExpensesAmt",
    "description": "Desc",
    "mission_desc": "MissionDesc",
}
# Columns taken from the Desc of the first group of each kind, as in Step 03
FIRST_GROUP_DESC = {
    "prog_srvc_accom_acty_2_grp_desc": "ProgSrvcAccomActy2Grp",
    "prog_srvc_accom_acty_3_grp_desc": "ProgSrvcAccomActy3Grp",
}
# Columns joining the Desc of every group of that kind: (group tag, separator)
ALL_GROUPS_DESC = {
    "prog_srvc_accom_acty_other_grp_desc": ("ProgSrvcAccomActyOtherGrp", " | "),
    "other_expenses_group_desc": ("OtherExpensesGrp", "; "),
}


def strip_namespaces(root):
    for elem in root.iter():
        if "}" in elem.tag:
            elem.tag = elem.tag.split("}", 1)[1]


def text(parent, path):
    if parent is None:
        return None
    elem = parent.find(path)
    return elem.text if elem is not None else None


def process_xml(path):
    """Return (status, row). status is '990', another return type, or 'error: ...'."""
    try:
        with open(path, "rb") as f:
            data = f.read()
        # Cheap check before parsing: only full Form 990 returns are kept
        head = data[:6000]
        start = head.find(b"<ReturnTypeCd>")
        if start != -1:
            return_type = head[start + 14: head.find(b"</ReturnTypeCd>", start)].decode().strip()
            if return_type != "990":
                return return_type, None
        root = ET.fromstring(data)
        strip_namespaces(root)
        header = root.find("ReturnHeader")
        irs990 = root.find("ReturnData/IRS990")
        if irs990 is None:
            return text(header, "ReturnTypeCd") or "no IRS990", None
        filer = header.find("Filer")
        us_address = filer.find("USAddress")
        address = us_address if us_address is not None else filer.find("ForeignAddress")
        officer = header.find("BusinessOfficerGrp")
        name_lines = [text(filer, f"BusinessName/BusinessNameLine{n}Txt") for n in (1, 2)]
        row = {
            "ein": text(filer, "EIN"),
            "return_timestamp": text(header, "ReturnTs"),
            "tax_period_end_date": text(header, "TaxPeriodEndDt"),
            "business_name": " ".join(n for n in name_lines if n) or None,
            "address": text(address, "AddressLine1Txt"),
            "city": text(address, "CityNm"),
            "state": (text(address, "StateAbbreviationCd") if us_address is not None
                      else text(address, "ProvinceOrStateNm") or text(address, "CountryCd")),
            "zip": text(address, "ZIPCd") if us_address is not None else text(address, "ForeignPostalCd"),
            "phone": text(filer, "PhoneNum"),
            "business_officer_name": text(officer, "PersonNm"),
            "business_officer_title": text(officer, "PersonTitleTxt"),
        }
        for column, tag in IRS990_FIELDS.items():
            row[column] = text(irs990, tag)
        officer_name = (row["business_officer_name"] or "").strip().upper()
        row["principal_office_salary"] = next(
            (text(g, "ReportableCompFromOrgAmt") for g in irs990.findall("Form990PartVIISectionAGrp")
             if officer_name and (text(g, "PersonNm") or "").strip().upper() == officer_name), None)
        states = [e.text or "" for e in irs990.findall("StatesWhereCopyOfReturnIsFldCd")]
        row["states_where_form_990_filed"] = "; ".join(states)
        row["states_where_form_990_filed_count"] = len(states)
        for column, tag in FIRST_GROUP_DESC.items():
            row[column] = text(irs990, f"{tag}/Desc")
        for column, (tag, sep) in ALL_GROUPS_DESC.items():
            descs = [text(g, "Desc") for g in irs990.findall(tag)]
            row[column] = sep.join(d for d in descs if d) or None
        return "990", row
    except Exception as exc:  # keep going; report at the end
        return f"error: {type(exc).__name__}", None


def list_xml_files(folder):
    files = []
    for dirpath, _, names in os.walk(folder):
        files += [os.path.join(dirpath, n) for n in names if n.lower().endswith(".xml")]
    return sorted(files)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input_folder")
    ap.add_argument("output_csv")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--limit", type=int, help="process only the first N files (for a quick test)")
    args = ap.parse_args()

    files = list_xml_files(args.input_folder)
    if args.limit:
        files = files[: args.limit]
    print(f"{len(files):,} XML files under {args.input_folder}; {args.workers} workers", flush=True)

    statuses, errors = Counter(), []
    start = time.time()
    with open(args.output_csv, "w", newline="", encoding="utf-8") as out, \
            ProcessPoolExecutor(max_workers=args.workers) as pool:
        writer = csv.DictWriter(out, fieldnames=COLUMNS)
        writer.writeheader()
        for i, (path, (status, row)) in enumerate(zip(files, pool.map(process_xml, files, chunksize=256)), 1):
            statuses[status] += 1
            if row is not None:
                writer.writerow(row)
            elif status.startswith("error"):
                errors.append((path, status))
            if i % 50_000 == 0:
                rate = i / (time.time() - start)
                print(f"  {i:,} files, {statuses['990']:,} Form 990 rows, "
                      f"{(len(files) - i) / rate / 60:.0f} min left", flush=True)

    print(f"Done in {(time.time() - start) / 60:.1f} min. Return types: {dict(statuses.most_common())}")
    print(f"Wrote {statuses['990']:,} rows to {args.output_csv}")
    if errors:
        err_path = os.path.splitext(args.output_csv)[0] + "_errors.txt"
        with open(err_path, "w") as f:
            f.writelines(f"{p}\t{s}\n" for p, s in errors)
        print(f"{len(errors):,} files could not be read; listed in {err_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
