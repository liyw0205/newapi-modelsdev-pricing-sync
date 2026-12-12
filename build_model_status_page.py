#!/usr/bin/env python3
from pathlib import Path
import sys

about_path = Path(sys.argv[1] if len(sys.argv) > 1 else "/root/newapi-manual/inject/about.html")
page_path = Path(sys.argv[2] if len(sys.argv) > 2 else "/root/newapi-manual/inject/model-status.html")
about = about_path.read_text(encoding="utf-8")
page = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex" />
  <title>Model Status</title>
  <style>
    html, body {{
      margin: 0;
      padding: 0;
      min-height: 100%;
      background: #f6f8fb;
    }}
    body {{
      padding: 16px;
    }}
  </style>
</head>
<body>
{about}
</body>
</html>
"""
page_path.write_text(page, encoding="utf-8")
print(page_path)
