# extract_appendix.py: write the appendix files of this brief into the repo
import os, re, sys
text = open(sys.argv[1]).read().split("# Appendix: reference implementation", 1)[1]
for m in re.finditer(r"### `([^`]+)`\n\n```\w*\n(.*?)\n```\n", text, re.S):
    os.makedirs(os.path.dirname(m.group(1)) or ".", exist_ok=True)
    open(m.group(1), "w").write(m.group(2) + "\n")
    print("wrote", m.group(1))
