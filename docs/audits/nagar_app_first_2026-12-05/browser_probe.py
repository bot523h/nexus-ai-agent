"""Isolated real Chromium smoke; no production services or credentials."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCREENSHOT = ROOT / "docs/audits/nagar_app_first_2026-12-05/evidence/A6-forbidden.png"

NODE = r"""
const {chromium} = require(process.env.PLAYWRIGHT_MODULE);
(async () => {
  const browser = await chromium.launch({executablePath:'/tmp/chromium', args:['--no-sandbox']});
  const context = await browser.newContext();
  const page = await context.newPage();
  const statuses = [];
  page.on('response', r => {
    if (r.url().includes('/studio/app/api/'))
      statuses.push([new URL(r.url()).pathname, r.status()]);
  });
  await page.goto('http://localhost:8768/studio/app/', {waitUntil:'networkidle'});
  await page.locator('#principal-token').fill(process.env.BROWSER_TEST_TOKEN);
  const loginResponse = page.waitForResponse(r=>r.url().endsWith('/login'));
  await page.locator('#login-submit').click();
  const loginStatus = (await loginResponse).status();
  await page.locator('#workspace').waitFor({state:'visible'});
  const cookies = await context.cookies();
  console.log('login_status', loginStatus, 'cookie_count', cookies.length,
    'httpOnly', cookies.map(c=>c.httpOnly), 'secure', cookies.map(c=>c.secure));
  await page.locator('#project-id').fill('audit-project');
  await page.locator('#load-sessions').click();
  await page.waitForResponse(r=>r.url().includes('/sessions?project_id=') && r.status()===200);
  const opened = page.waitForResponse(r=>r.url().endsWith('/ibpc/sessions'));
  await page.locator('#open-session').click();
  const openedStatus = (await opened).status();
  if (openedStatus !== 201) throw new Error('session creation failed');
  console.log('session_create_status', openedStatus);
  await page.waitForFunction(() =>
    document.querySelector('#session-state').textContent.includes('epoch')); 
  await page.locator('[name=asset_id]').fill('unknown-asset');
  await page.locator('[name=source_path]').fill('../outside');
  await page.locator('[name=text]').fill('render');
  const forbidden = page.waitForResponse(r=>r.url().endsWith('/turns') && r.status()===403);
  await page.locator('#submit-turn').click();
  await forbidden;
  await page.waitForFunction(() =>
    document.querySelector('#composer-hint').textContent.includes('دسترسی')); 
  console.log('forbidden_message', await page.locator('#composer-hint').textContent());
  await page.screenshot({path:process.env.SCREENSHOT_PATH});
  await page.reload({waitUntil:'networkidle'});
  console.log('after_reload_workspace_visible',await page.locator('#workspace').isVisible());
  await page.locator('#project-id').fill('another-project');
  const denied = page.waitForResponse(r=>r.url().includes('/sessions?project_id=another-project'));
  await page.locator('#load-sessions').click();
  console.log('other_project_status',(await denied).status());
  await page.locator('#logout').click();
  await page.locator('#login').waitFor({state:'visible'});
  const afterLogout = await page.evaluate(async()=> (await fetch('/studio/app/api/me')).status);
  console.log('after_logout_me',afterLogout);
  await browser.close();
})().catch(e=>{ console.error(e.stack); process.exitCode=1; });
"""


async def main() -> None:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    print("tested_sha", head, "utc", datetime.now(timezone.utc).isoformat(), flush=True)
    with tempfile.TemporaryDirectory(prefix="nagar-browser-probe-") as folder:
        root = Path(folder)
        os.environ.update(
            {
                "NEXUS_STUDIO_AUTH_DB": str(root / "auth.sqlite3"),
                "NEXUS_STUDIO_WORKSPACE_ROOT": str(root / "workspace"),
                "NEXUS_STUDIO_ASSET_ROOT": str(root / "workspace"),
                "NEXUS_DB_PATH": str(root / "app.sqlite"),
                "NEXUS_STUDIO_ACTIVE_REVISION": "0",
                "NEXUS_IBPC_APPROVAL_KEY_RING": json.dumps(
                    {"active": base64.b64encode(secrets.token_bytes(32)).decode()}
                ),
                "NEXUS_IBPC_APPROVAL_ACTIVE_KEY_ID": "active",
            }
        )
        token = secrets.token_urlsafe(32)
        from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
        from nexus_ai_agent.application.principal import PrincipalId
        from nexus_ai_agent.nagar.ibpc.authority import StudioRole

        principal = PrincipalId.new().value
        store = StudioPrincipalAuthStore(root / "auth.sqlite3")
        store.register_principal(
            principal, tenant_id="audit-tenant", raw_token=token, allow_system_bootstrap=True
        )
        store.bind_channel(
            principal,
            channel="studio",
            external_subject="audit-subject",
            user_id=1,
            chat_id=1,
            allow_system_bootstrap=True,
        )
        store.ensure_project("audit-project", tenant_id="audit-tenant", active_revision_id="0")
        store.grant_membership(
            "audit-project",
            principal,
            role=StudioRole.OWNER,
            granted_by="system",
            allow_system_bootstrap=True,
        )
        store.close()
        import uvicorn

        from nexus_ai_agent.api.app import app

        server = uvicorn.Server(
            uvicorn.Config(app, host="0.0.0.0", port=8768, log_level="warning", access_log=False)
        )
        task = asyncio.create_task(server.serve())
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("server exited before startup")
                await asyncio.sleep(0.05)
            env = os.environ.copy()
            env.update(
                {
                    "BROWSER_TEST_TOKEN": token,
                    "SCREENSHOT_PATH": str(SCREENSHOT),
                    "PLAYWRIGHT_MODULE": str(
                        ROOT / ".venv/browser-tools/node_modules/playwright-core"
                    ),
                    "LD_LIBRARY_PATH": "/tmp/nagar-chromium-libs/lib",
                }
            )
            child = await asyncio.create_subprocess_exec("node", "-e", NODE, env=env)
            code = await asyncio.wait_for(child.wait(), timeout=90)
            if code:
                raise RuntimeError(f"browser probe failed with exit {code}")
            print("screenshot_sha256", hashlib.sha256(SCREENSHOT.read_bytes()).hexdigest())
        finally:
            server.should_exit = True
            await task


if __name__ == "__main__":
    asyncio.run(main())
