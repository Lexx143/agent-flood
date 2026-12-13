"""Deterministic demo commands. They use neither a network nor a model."""

import sys

task = sys.stdin.read()
role = sys.argv[1]
if role == "writer":
    print(f"Words: {len(task.split())}")
elif role == "tester":
    print("Question mark:", "yes" if "?" in task else "no")
elif role == "editor":
    import json

    data = json.loads(task.split("\n", 1)[1])
    print("Received reviews:", len(data["reviews"]))
else:
    raise SystemExit(1)
