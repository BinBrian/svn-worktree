FROM python:3.12-slim-bookworm AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends git subversion ca-certificates \
    && rm -rf /var/lib/apt/lists/*
ENV SVNWT_SVN_CONFIG_DIR=/tmp/svn-config PYTHONDONTWRITEBYTECODE=1
COPY svnwt/ /usr/local/lib/python3.12/site-packages/svnwt/
RUN printf '#!/bin/sh\nexec python -I -m svnwt "$@"\n' > /usr/local/bin/svnwt \
    && chmod +x /usr/local/bin/svnwt \
    && git config --global user.name "Eval Developer" \
    && git config --global user.email eval@example.invalid

FROM runtime AS seed
WORKDIR /build
COPY fixtures.py cases.json ./
RUN python - <<'PY'
import json
from pathlib import Path
from fixtures import build_fixture

# All native SVN URLs and linked Git worktrees refer to the final /case path.
root = Path("/case")
for name in sorted({c["fixture"] for c in json.loads(Path("cases.json").read_text())["cases"]}):
    dst = Path("/seeds") / name
    dst.mkdir(parents=True)
    before = build_fixture(name, root, write_snapshot=False)
    (dst / "before.json").write_text(json.dumps(before))
    root.rename(dst / "case")
PY
