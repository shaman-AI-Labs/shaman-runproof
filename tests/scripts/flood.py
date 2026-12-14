# Test-only script: floods stdout. Must end as OUTPUT_LIMIT (prefix hash recorded, no full-output hash).
import sys
chunk = "x" * 65536
for _ in range(400):
    sys.stdout.write(chunk)
sys.stdout.flush()
