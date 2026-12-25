"""Does the Knowledge Base find the right runbook? Asks it the same questions as the unit test asks the local files.

python scripts/check_runbooks.py [--profile NAME]
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from crew.__main__ import knowledge_base
from tests.test_runbooks import SEARCHES


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--profile", default="incident-investigator-dev")
    runbooks = knowledge_base(parser.parse_args().profile)
    right = 0
    for query, expected in SEARCHES.items():
        found = [passage["runbook"] for passage in runbooks.search(query, 3)]
        right += found[:1] == [expected]
        print(f"{'ok  ' if found[:1] == [expected] else 'FAIL'} {query}: {found}")
    print(f"{right} of {len(SEARCHES)}")
    return 0 if right == len(SEARCHES) else 1


if __name__ == "__main__":
    sys.exit(main())
