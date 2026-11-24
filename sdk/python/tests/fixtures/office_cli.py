"""Office JSON subprocess peer for SDK argv/result tests.

Engine behavior belongs to the real CLI chain (core/tests/test_office_cli_convert.py);
this script only records the argv it was given and answers in the Atlas CLI's
JSON shape.
"""

import json
import sys
from pathlib import Path

receipt = Path(sys.argv[1])
arguments = sys.argv[2:]
receipt.write_text(json.dumps(arguments), encoding="utf-8")

# The SDK launches `atlas office <command>`; the fixture peer speaks the command
# surface directly, so drop the group token before reading the options.
if arguments and arguments[0] == "office":
    arguments = arguments[1:]
command = arguments[0] if arguments else ""
values = dict(zip(arguments[1::2], arguments[2::2]))
source = Path(values.get("--input", ""))
output = Path(values.get("--output", ""))
name = source.name

if name == "error.docx":
    print(json.dumps({"code": "invalid-document", "error": "Document cannot be loaded."}), file=sys.stderr)
    sys.exit(1)
if name == "crash.docx":
    print("engine process unavailable", file=sys.stderr)
    sys.exit(7)
if name == "invalid.docx":
    print(json.dumps({"backend": "native", "outputPath": 3, "missingFonts": []}))
    sys.exit(0)
if name == "invalid-bytes.docx":
    sys.stdout.write("not json")
    sys.exit(0)
if name == "timeout.docx":
    output.write_text("partial output", encoding="utf-8")
    output.unlink()
    print(json.dumps({"code": "timeout", "error": "Conversion timed out."}), file=sys.stderr)
    sys.exit(1)

output.parent.mkdir(parents=True, exist_ok=True)
output.write_text("converted fixture", encoding="utf-8")
if command != "convert":
    print(json.dumps({"code": "unsupported", "error": f"unexpected command: {command}"}), file=sys.stderr)
    sys.exit(2)
print(json.dumps({
    "backend": "native",
    "outputPath": str(output.resolve()),
    "missingFonts": [],
}))