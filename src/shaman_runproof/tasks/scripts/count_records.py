"""Approved demo script (runs inside the sandbox): count records in a CSV file.

Usage: count_records.py <input file> <has_header: true|false>
Prints one JSON object: {"records": <int>, "input_sha256": "<hex>"}.
With has_header=false on a file that has a header, the header is counted as a record — a plausible, valid-looking
but wrong answer that the independent verifier must reject (ASSERTION_FAILED).
"""
import csv
import hashlib
import json
import sys

path, has_header = sys.argv[1], sys.argv[2] == "true"
with open(path, "rb") as f:
    data = f.read()
rows = [r for r in csv.reader(data.decode("utf-8").splitlines()) if r]
count = len(rows) - (1 if has_header and rows else 0)
print(json.dumps({"records": count, "input_sha256": hashlib.sha256(data).hexdigest()}))
