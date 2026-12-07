"""Same-origin HTML shell for sign-in feedback and Agent consent."""

from html import escape


def identity_panel(title: str, heading: str, body_html: str, *, prefix: str = "") -> str:
    """Wrap trusted markup. Callers escape values substituted into body_html."""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escape(title)} · 宋城企业知识库</title>
  <link rel="icon" href="{escape(prefix)}/kb/assets/favicon.svg" type="image/svg+xml">
  <link rel="stylesheet" href="{escape(prefix)}/kb/assets/vendor/secondary-bootstrap.css">
  <link rel="stylesheet" href="{escape(prefix)}/kb/assets/kb.css">
  <link rel="stylesheet" href="{escape(prefix)}/kb/assets/secondary.css">
</head>
<body class="kb-secondary">
  <header class="secondary-header"><div class="secondary-header-inner">
    <a class="brand" href="{escape(prefix)}/kb">宋城企业知识库</a>
  </div></header>
  <main class="identity-surface"><h1>{escape(heading)}</h1>{body_html}</main>
</body>
</html>"""
