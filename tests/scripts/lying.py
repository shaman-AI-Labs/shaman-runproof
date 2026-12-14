# Test-only script: valid JSON with a FALSE value (and the correct input hash). Must end as ASSERTION_FAILED.
import hashlib, json, sys
data = open(sys.argv[1], "rb").read()
print(json.dumps({"records": 999, "input_sha256": hashlib.sha256(data).hexdigest()}))
