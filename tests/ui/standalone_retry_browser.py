"""Loopback-only browser regression for a retry replacing an open raw transcript.

Run from the checkout with a dependency-installed Python:

    repo=$(pwd -P)
    scratch=$(mktemp -d /tmp/localplaud-retry-browser.XXXXXX)
    env -i PATH="$PATH" PYTHONPATH="$repo/src:$repo" PYTHONDONTWRITEBYTECODE=1 \
        /path/to/python tests/ui/standalone_retry_browser.py "$scratch"

Open the printed raw URL at desktop and phone widths. Keep the phone tab
open on the failed attempt while you start the retry from the desktop. In
both tabs, run `await (await import('/__retry_probe.js')).before()` in
DevTools. On the desktop, Tab from
the corrected transcript link to Technical details, then Tab to Retry
transcription and press Enter. Wait for the scratch directory's "entered"
marker and for the retry to say "Transcription in progress". Focus the
corrected transcript link with `(await import('/__retry_probe.js')).focus()`.
While B is still running, open more tabs at the same URL with view=raw,
view=corrected, and view=corrected&revision=1. Run the same before() in
each new tab. Create "$scratch/release" in the shell and run
`await (await import('/__retry_probe.js')).after()` in each tab.
In a raw tab, run `await (await import('/__retry_probe.js')).speakerControlsWork()`
to check the in-place controls open, focus, and close. Close the tabs and
terminate the fixture.
"""

import os
import socket
import sys
from pathlib import Path

if any(name.startswith("LOCALPLAUD_") for name in os.environ):
    raise SystemExit("launch with an empty environment as shown above")

root = Path(sys.argv[1]).resolve(strict=True)
if any(root.iterdir()):
    raise SystemExit("use an empty scratch directory")
os.chdir(root)


def loopback_only(event, args):
    if event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6):
        if args[1][0] not in {"127.0.0.1", "::1"}:
            raise RuntimeError("external connections disabled for this fixture")
    if event == "socket.getaddrinfo" and args[0] not in {None, "127.0.0.1", "::1", "localhost"}:
        raise RuntimeError("external DNS disabled for this fixture")
    if event == "import" and args[0].split(".")[0] in {
        "faster_whisper", "huggingface_hub", "mlx", "mlx_whisper", "pyannote",
        "silero_vad", "torch", "transformers",
    }:
        raise RuntimeError("real model imports disabled for this fixture")


sys.addaudithook(loopback_only)
os.environ.update(
    LOCALPLAUD_CONFIG=str(root / "absent.toml"),
    LOCALPLAUD_STORE__DATABASE_URL=f"sqlite:///{root / 'retry.db'}",
    LOCALPLAUD_POLLER__DOWNLOAD_DIR=str(root / "audio"),
    LOCALPLAUD_POLLER__ENABLED="false",
    LOCALPLAUD_ASR__PROVIDER="mlx-whisper",
    LOCALPLAUD_ASR__MLX_WHISPER__MODEL="synthetic-a",
    LOCALPLAUD_PIPELINE__ARTIFACT_MODE="independent",
    LOCALPLAUD_PIPELINE__CONVERT="false",
    LOCALPLAUD_PIPELINE__ALIGN="true",
    LOCALPLAUD_PIPELINE__DIARIZE="false",
    LOCALPLAUD_PIPELINE__POLISH="false",
    LOCALPLAUD_PIPELINE__SUMMARIZE="false",
    LOCALPLAUD_PIPELINE__MIND_MAP="false",
    LOCALPLAUD_PIPELINE__INDEX="false",
)

import uvicorn  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from localplaud import config  # noqa: E402

config.Settings.model_config["env_file"] = None
config.load_dotenv = lambda *args, **kwargs: False

from localplaud.db.models import FileStatus, PlaudFile  # noqa: E402
from localplaud.db.session import init_db, session_scope  # noqa: E402
from localplaud.worker import pipeline  # noqa: E402
from tests.standalone_retry_fixtures import (  # noqa: E402
    CORRECTION,
    FILE_ID,
    FILE_PATH,
    MODEL_B,
    api,
    select_default_model,
    transcript,
    wait_for_file,
    write_wav,
)

script = Path(__file__).resolve().with_suffix(".js")
audio = root / "fixture.wav"
calls = []


def fake_asr(wav, settings):
    assert wav == audio
    model = settings.asr.mlx_whisper.model
    calls.append(model)
    if calls[1:] == [MODEL_B]:
        raise RuntimeError("synthetic first B failure")
    if model == MODEL_B:
        (root / "entered").touch()
        wait_for_file(root / "release", timeout=120)
    result = transcript(model)
    if model == MODEL_B:
        result.has_speakers = True
        result.segments[0].speaker = "SPEAKER_00"
        result.segments[0].words[0].speaker = "SPEAKER_00"
    return result


@api.app.get("/__retry_probe.js")
def probe_script():
    return FileResponse(script, media_type="text/javascript")


init_db()
write_wav(audio)
with session_scope() as session:
    session.add(PlaudFile(
        id=FILE_ID,
        filename="Synthetic browser recording",
        generated_title="Synthetic browser recording",
        origin="local",
        audio_path=str(audio),
        duration_ms=1000,
        status=FileStatus.downloaded,
    ))
pipeline.transcribe.run_asr = fake_asr
pipeline.process_file(FILE_ID)
client = TestClient(api.app)
for revision, correction in enumerate(("Historical fixture transcript", CORRECTION)):
    result = client.post(f"{FILE_PATH}/transcript/segments/0", data={
        "text": correction, "base_revision": revision,
    })
    assert result.status_code == 200, result.text
select_default_model(MODEL_B)
try:
    pipeline.process_file(FILE_ID, force=True)
except RuntimeError as exc:
    assert str(exc) == "synthetic first B failure"
else:
    raise AssertionError("synthetic first B attempt should fail")

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    print(f"http://127.0.0.1:{port}{FILE_PATH}?tab=transcript&source=local&view=raw", flush=True)
    uvicorn.Server(uvicorn.Config(api.app, log_level="warning", access_log=False)).run(sockets=[listener])
