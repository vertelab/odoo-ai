#!/usr/bin/env python3
"""pfiles-xmlcheck.py -- parse every XML file the gate was handed.

Gate 4's second half: a data file that does not parse is a module that cannot
load. This lives in a file rather than in the workflow because a heredoc
(`python - <<'PY'`) shares stdin with the pipe feeding it -- the script body
wins, the file list is lost, and the check approves everything it was given.
That is not a theoretical risk: it is what this check did until 2026-12-14.

Usage:
    git ls-files '*.xml' | xargs -0 -r python .github/pfiles-xmlcheck.py

Exit:
    0  every file parsed
    1  at least one file did not parse -- named on stdout
    2  no files given (a check that inspected nothing must not look green)
"""

import sys
import xml.etree.ElementTree as ET


def main(argv):
    files = [f for f in argv if f.strip()]
    if not files:
        print("pfiles-xmlcheck: no files to check -- a missing file list is an "
              "error, not a pass", file=sys.stderr)
        return 2

    bad = []
    for path in files:
        try:
            ET.parse(path)
        except ET.ParseError as exc:
            bad.append("%s: %s" % (path, exc))
        except OSError as exc:
            bad.append("%s: %s" % (path, exc))

    for line in bad:
        print(line)
    print("pfiles-xmlcheck: %d file(s), %d bad" % (len(files), len(bad)),
          file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
