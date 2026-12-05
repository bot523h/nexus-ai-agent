import json
import subprocess
from pathlib import Path


def test_forbidden_is_distinct_from_login_required() -> None:
    script = Path(__file__).parents[2] / "src/nexus_ai_agent/web/studio_surface/studio.js"
    program = (
        "const s=require(process.argv[1]);"
        "console.log(JSON.stringify([s.statusFromError({status:401}),"
        "s.statusFromError({status:403}),s.statusMessage(s.statusFromError({status:403}))]));"
    )
    result = subprocess.run(
        ["node", "-e", program, str(script)], check=True, capture_output=True, text=True, timeout=30
    )
    unauthorized, forbidden, message = json.loads(result.stdout)
    assert unauthorized == "unauthorized"
    assert forbidden == "forbidden"
    assert "وارد شوید" not in message
    assert "دسترسی" in message
