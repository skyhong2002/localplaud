#!/usr/bin/env python3
"""Add one fixed long-meeting recording to a synthetic demo library.

The recording workspace UX benchmark needs a stable, realistic worst case that
the general demo library does not cover: a two-hour mixed Taiwan Mandarin /
English meeting with a very long title, five speakers (one unnamed), a long
multi-section note plus a second note and an editable note, a mind map,
corrected transcript revisions, and a single-file Ask answer with playable
citations. Every word is invented; nothing contacts Plaud or a model provider.

Usage (after ``scripts/seed_demo.py --out DIR``)::

    python scripts/seed_workspace_benchmark.py --demo DIR [--no-audio]

The recording id is always ``bench-long-meeting-0001`` so screenshots, task
scripts, and reviewers can address the same screen in every round.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import random
import sys
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

FILE_ID = "bench-long-meeting-0001"
TITLE = (
    "2027 Q1 行動版上線前跨部門檢查：通知權限、資料遷移、客服交接與 Android 推播回歸測試決議"
    "（第 3 次，含 vendor 同步）"
)
DURATION_S = 2 * 3600 + 3 * 60 + 17.0
PEOPLE = {
    "SPEAKER_00": "林雅婷",
    "SPEAKER_01": "陳志豪",
    "SPEAKER_02": "Priya Raman",
    "SPEAKER_03": "王小美",
    # SPEAKER_04 stays unnamed on purpose (vendor guest).
}

# (topic heading, key facts [unique, cited by the note], filler lines [cycled])
TOPICS: list[tuple[str, list[tuple[str, str]], list[str]]] = [
    (
        "上線時程與範圍",
        [
            ("SPEAKER_00", "今天主要確認行動版 3.0 能不能在一月二十日上線，範圍只包含通知中心、權限精簡跟資料遷移。"),
            ("SPEAKER_00", "離線編輯和多帳號切換正式移到三月版，這次不要再塞進來了。"),
            ("SPEAKER_01", "如果一月十三號的 code freeze 守不住，上線日就順延一週，不要壓縮 QA 時間。"),
        ],
        [
            "我先確認一下大家手上的版本，都是 release branch 最新的 build 嗎？",
            "這個範圍我同意，但是要讓業務那邊知道多帳號延後的原因。",
            "那我們就照這個範圍走，有變動再在頻道裡同步。",
        ],
    ),
    (
        "通知權限流程",
        [
            ("SPEAKER_02", "On Android 14 we saw the permission prompt fire before the explanation screen in about 12 percent of fresh installs."),
            ("SPEAKER_00", "決定先顯示說明頁，使用者按繼續之後才跳系統權限視窗，拒絕的人七天內不再詢問。"),
            ("SPEAKER_01", "推播 token 註冊失敗的時候要寫進診斷頁，不然客服完全查不到原因。"),
        ],
        [
            "So the explanation screen copy is final, design signed off yesterday.",
            "通知的預設分類要不要先只開會議提醒？其他的讓使用者自己打開。",
            "我覺得七天的間隔可以接受，太常問反而會被直接拒絕。",
        ],
    ),
    (
        "資料遷移與回滾",
        [
            ("SPEAKER_01", "舊版本地資料庫遷移我們跑過二十三萬筆測試資料，最慢的手機大概要四十秒。"),
            ("SPEAKER_01", "遷移失敗會保留舊資料庫，下次啟動自動重試，最多三次，之後顯示聯絡客服。"),
            ("SPEAKER_00", "回滾計畫是 server 端開關，可以在十五分鐘內把新版功能關掉，不需要重新送審。"),
        ],
        [
            "四十秒有點久，啟動畫面要有進度，不然使用者會以為當掉。",
            "遷移的 log 會不會包含個資？這個要再確認一次。",
            "測試資料是合成的，沒有用到真實使用者的內容。",
        ],
    ),
    (
        "Android 推播回歸測試",
        [
            ("SPEAKER_02", "I will own the Android push regression suite, and the full run will be green by January ninth."),
            ("SPEAKER_02", "Xiaomi and OPPO devices still drop high-priority messages when battery saver is on, so we need a manual checklist for those."),
            ("SPEAKER_04", "我們 vendor 這邊可以提供十台實機，下週三之前寄到辦公室。"),
        ],
        [
            "The automated suite covers Pixel and Samsung, but not the aggressive OEM battery modes.",
            "實機到了之後誰負責登記？不要又像上次找不到。",
            "We should record the exact OS build for each failure.",
        ],
    ),
    (
        "客服交接與 FAQ",
        [
            ("SPEAKER_03", "客服這邊需要在一月十五號前拿到 FAQ 初稿，至少要涵蓋通知收不到跟遷移失敗兩種情況。"),
            ("SPEAKER_03", "上次改版第一週進線量多了百分之三十五，這次希望 app 裡就能自助排除。"),
            ("SPEAKER_00", "FAQ 由我起草，小美負責審核用詞，十五號前放到 help center 草稿區。"),
        ],
        [
            "客服的話術要跟 app 裡的文字一致，不然使用者會更混亂。",
            "我們可以把診斷頁的截圖放進 FAQ 裡面嗎？",
            "如果有新的錯誤代碼，也要同步給客服。",
        ],
    ),
    (
        "隱私與資料保存",
        [
            ("SPEAKER_01", "新的診斷 log 只保留十四天，而且上傳前會把電話跟 email 遮罩。"),
            ("SPEAKER_00", "法務要求在設定頁加一個「匯出我的資料」入口，這次先做 email 寄送，不做即時下載。"),
        ],
        [
            "十四天是法務建議的上限，我們不要自己延長。",
            "遮罩的規則要寫成測試，不然之後很容易被改壞。",
            "匯出的格式先用 JSON，之後再看需不需要 CSV。",
        ],
    ),
    (
        "風險與未決事項",
        [
            ("SPEAKER_02", "The biggest open risk is still the OEM push delivery; we cannot fix it, only detect and explain it."),
            ("SPEAKER_00", "還沒決定的是平板版面要不要跟著上線，下週一由設計提出兩個方案再決定。"),
            ("SPEAKER_01", "第三方分析 SDK 的新版本有 crash 回報，先鎖在舊版，不在這次升級。"),
        ],
        [
            "如果平板不上線，我們要在商店頁面說明嗎？",
            "Let's keep the risk register in the release doc, not in chat.",
            "這個風險我們沒有辦法完全解決，只能降低影響。",
        ],
    ),
    (
        "總結與下次會議",
        [
            ("SPEAKER_00", "我重複一下今天的決議：一月二十日上線、說明頁先於權限視窗、server 開關作為回滾方式。"),
            ("SPEAKER_00", "下次檢查會議訂在一月十四號下午兩點，主要看回歸測試結果跟 FAQ 初稿。"),
        ],
        [
            "大家有沒有其他要補充的？沒有的話我們就先到這裡。",
            "會議紀錄我晚點整理好寄出，有錯再直接回覆修正。",
            "謝謝大家，今天辛苦了。",
        ],
    ),
]

NOTE_MINUTES = """# {title}

## 會議摘要
- 本次為行動版 3.0 上線前第三次跨部門檢查，確認一月二十日上線的範圍、風險與各單位交付期限。
- 範圍限定為**通知中心、權限精簡、資料遷移**三項；離線編輯與多帳號切換移至三月版。
- 主要風險仍是部分 Android 品牌在省電模式下推播延遲，只能偵測與說明，無法由 app 端修正。

## 1. 上線時程與範圍
- 目標上線日：**2027 年 1 月 20 日**。
- Code freeze：**1 月 13 日**；若無法守住，上線日順延一週，不壓縮 QA 時間。
- 離線編輯、多帳號切換確定延至三月版，需向業務說明延後原因。
- 有任何範圍變動，在專案頻道同步，不在私訊中決定。

## 2. 通知權限流程
- QA 觀察：Android 14 全新安裝時，約 12% 的情況權限視窗早於說明頁出現。
- **決議**：先顯示說明頁，使用者按「繼續」後才跳系統權限視窗。
- 拒絕通知權限的使用者，七天內不再詢問。
- 推播 token 註冊失敗需寫入 app 內診斷頁，供客服查詢。
- 通知預設分類先只開啟「會議提醒」，其餘由使用者自行開啟（待設計確認）。

## 3. 資料遷移與回滾
- 已以 23 萬筆合成測試資料驗證遷移；最慢機型約需 40 秒。
- 啟動畫面需顯示遷移進度，避免使用者誤以為當機。
- 遷移失敗時保留舊資料庫，下次啟動自動重試，最多三次，之後顯示聯絡客服。
- **回滾方式**：server 端功能開關，可在 15 分鐘內關閉新版功能，無須重新送審。
- 需再確認遷移 log 不含個人資料。

## 4. Android 推播回歸測試
- Priya 負責 Android 推播回歸測試，完整測試需在 **1 月 9 日**前全數通過。
- 小米、OPPO 在省電模式下仍會丟失高優先度訊息，需另訂手動檢查清單。
- 自動化測試目前涵蓋 Pixel 與 Samsung，未涵蓋 OEM 激進省電模式。
- Vendor 可提供 10 台實機，下週三前寄到辦公室；需指定專人登記。
- 每個失敗案例需記錄確切的 OS build。

## 5. 客服交接與 FAQ
- 客服需在 **1 月 15 日**前取得 FAQ 初稿，至少涵蓋「通知收不到」與「遷移失敗」。
- 上次改版第一週客服進線量增加 35%；本次希望使用者能在 app 內自助排除。
- FAQ 由雅婷起草、小美審核用詞，15 日前放入 help center 草稿區。
- 客服話術需與 app 內文字一致；新的錯誤代碼要同步給客服。

## 6. 隱私與資料保存
- 新診斷 log 僅保留 14 天，上傳前遮罩電話與 email。
- 遮罩規則需寫成自動化測試，避免日後被改壞。
- 法務要求設定頁新增「匯出我的資料」；本次先做 email 寄送，不做即時下載，格式先用 JSON。

## 7. 風險與未決事項
- OEM 推播延遲：無法修正，只能偵測並在 app 與 FAQ 中說明。
- 平板版面是否同步上線**尚未決定**；下週一由設計提出兩個方案後決定。
- 第三方分析 SDK 新版有 crash 回報，本次鎖定舊版，不升級。
- 風險清單統一維護在 release 文件，不在聊天中追蹤。

## 決議事項
1. 1 月 20 日上線，範圍限定通知中心、權限精簡、資料遷移。
2. 說明頁先於系統權限視窗；拒絕者七天內不再詢問。
3. 回滾以 server 端開關進行，目標 15 分鐘內生效。
4. 分析 SDK 本次不升級。

## 待辦事項
- [ ] Android 推播回歸測試全數通過 — **Priya Raman**，1 月 9 日
- [ ] 小米、OPPO 省電模式手動檢查清單 — **Priya Raman**
- [ ] 寄送 10 台測試實機並登記 — **Vendor（說話者 5）**，下週三
- [ ] 推播 token 失敗寫入診斷頁 — **陳志豪**
- [ ] 遷移進度畫面與重試流程 — **陳志豪**
- [ ] 確認遷移 log 不含個資 — **陳志豪**
- [ ] FAQ 初稿 — **林雅婷**，1 月 15 日
- [ ] FAQ 用詞審核 — **王小美**，1 月 15 日
- [ ] 平板版面兩個方案 — **設計**，下週一
- [ ] 下次檢查會議：1 月 14 日 14:00 — **林雅婷**
"""

NOTE_HIGHLIGHTS = """# {title}

## 重點摘要
- 1 月 20 日上線，範圍只有通知中心、權限精簡與資料遷移。
- 說明頁先於權限視窗；拒絕者七天內不再詢問。
- 回滾靠 server 開關，15 分鐘內可關閉新功能。

## 關鍵時刻
- Priya 承諾 1 月 9 日前完成 Android 推播回歸測試。
- 客服提醒上次改版首週進線量增加 35%。
- 平板版面是否上線尚未決定。

## 後續追蹤
- 1 月 14 日 14:00 下次檢查會議：看回歸測試結果與 FAQ 初稿。
"""

USER_NOTE = """- 問設計：平板兩個方案的差異在哪？
- 跟法務確認 email 匯出的寄送上限
- 1/14 會議前先看 Priya 的測試報告
"""


def _load_seed_demo():
    path = Path(__file__).with_name("seed_demo.py")
    spec = importlib.util.spec_from_file_location("seed_demo", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["seed_demo"] = module
    spec.loader.exec_module(module)
    return module


def _segments(seed_demo, rng: random.Random) -> tuple[list, dict[str, float]]:
    from localplaud.asr.base import Segment

    segments: list = []
    fact_starts: dict[str, float] = {}
    span = DURATION_S / len(TOPICS)
    t = 1.2
    for topic_index, (_heading, facts, fillers) in enumerate(TOPICS):
        topic_end = (topic_index + 1) * span
        fact_slots = sorted(rng.sample(range(2, 40), len(facts)))
        k = 0
        fact_index = 0
        speaker_cycle = ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02", "SPEAKER_03", "SPEAKER_04"]
        while t < topic_end - 2:
            if fact_index < len(facts) and k == fact_slots[fact_index]:
                speaker, text = facts[fact_index]
                fact_index += 1
            else:
                text = fillers[k % len(fillers)]
                speaker = speaker_cycle[(k + topic_index) % len(speaker_cycle)]
            is_en = text[:1].isascii()
            length = max(3.0, len(text) * (0.07 if is_en else 0.26)) * rng.uniform(0.9, 1.2)
            start = round(t, 2)
            end = round(min(topic_end - 0.5, t + length), 2)
            if end - start < 1.5:
                break
            if text not in fact_starts and any(text == f[1] for f in facts):
                fact_starts[text] = start
            segments.append(
                Segment(
                    text=text, start=start, end=end, speaker=speaker,
                    words=seed_demo._words(text, start, end, speaker, rng),
                )
            )
            k += 1
            t = end + rng.uniform(0.6, 4.5)
        t = max(t, topic_end + 0.8)
    return segments, fact_starts


def build(demo: Path, *, audio: bool = True, now: datetime | None = None,
          locale: str = "zh-Hant-TW", ask_enabled: bool = True) -> dict:
    demo = demo.resolve()
    os.environ["LOCALPLAUD_STORE__DATABASE_URL"] = f"sqlite:///{demo / 'localplaud.db'}"
    os.environ["LOCALPLAUD_POLLER__DOWNLOAD_DIR"] = str(demo / "audio")

    seed_demo = _load_seed_demo()
    import localplaud.db.session as db_session
    from localplaud.config import get_settings

    db_session._engine = None
    db_session._Session = None
    get_settings(reload=True)

    from localplaud.db.models import (
        AskMessage,
        AskThread,
        FileStatus,
        Folder,
        PlaudFile,
        Speaker,
        StageAttempt,
        StageName,
        StageRun,
        Summary,
        Tag,
        Transcript,
        TranscriptRevision,
        UserNote,
    )
    from localplaud.db.session import init_db, session_scope
    from localplaud.preferences import get_workspace_preferences, save_workspace_preferences
    from localplaud.store.speakers import speaker_keys_from_segments, sync_speakers
    from localplaud.worker.summary_templates import get_template, template_snapshot

    init_db()
    rng = random.Random(20270120)
    now = now or datetime.now(UTC)
    start = (now - timedelta(hours=5)).replace(minute=0, second=0, microsecond=0)
    duration_ms = int(DURATION_S * 1000)
    segments, fact_starts = _segments(seed_demo, rng)
    seg_dicts = [asdict(s) for s in segments]

    with session_scope() as session:
        # Benchmark conditions: the Taiwan Mandarin interface with Ask shown,
        # because the fixed task continues from notes into single-file Ask.
        preferences = get_workspace_preferences(session)
        save_workspace_preferences(
            session, preferences | {"locale": locale, "ask_enabled": ask_enabled}
        )
        # Idempotent: drop every row that belongs to a previous benchmark run.
        from localplaud.db.models import Base

        session.query(AskMessage).filter(
            AskMessage.thread_id.in_(
                session.query(AskThread.id).filter(AskThread.file_id == FILE_ID)
            )
        ).delete(synchronize_session=False)
        for table in reversed(Base.metadata.sorted_tables):
            if "file_id" in table.c and table.name != "plaud_files":
                session.execute(table.delete().where(table.c.file_id == FILE_ID))
        session.execute(PlaudFile.__table__.delete().where(PlaudFile.id == FILE_ID))
        session.flush()
        row = PlaudFile(
            id=FILE_ID,
            filename=start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S"),
            generated_title=TITLE,
            generated_title_provider="ollama",
            generated_title_model="qwen3:14b",
            duration_ms=duration_ms,
            start_time_ms=int(start.timestamp() * 1000),
            end_time_ms=int(start.timestamp() * 1000) + duration_ms,
            filesize=int(DURATION_S * 1000),
            scene=1,
            is_trash=False,
            origin="plaud",
            status=FileStatus.done,
            note_template_key="plaud-meeting-minutes",
            created_at=start + timedelta(minutes=130),
            raw={"demo": True, "benchmark": "recording-workspace"},
        )
        session.add(row)
        folder = session.query(Folder).filter(Folder.name == "Product team").first()
        if folder is not None:
            row.folder = folder
        for tag in session.query(Tag).filter(Tag.name.in_(["action-items", "重要"])):
            row.tags.append(tag)
        if audio:
            path = demo / "audio" / FILE_ID / "audio.opus"
            if not path.exists():
                seed_demo._audio(path, DURATION_S, 7, demo / ".tone-cache")
            row.audio_path = str(path)
            row.downloaded_at = start + timedelta(minutes=125)

        stage_meta = [
            (StageName.convert, "ffmpeg", "opus->wav16k"),
            (StageName.transcribe, "mlx-whisper", "mlx-community/whisper-large-v3-turbo"),
            (StageName.align, "whisperx", "wav2vec2-auto"),
            (StageName.diarize, "pyannote", "pyannote/speaker-diarization-community-1"),
            (StageName.summarize, "ollama", "qwen3:14b"),
            (StageName.mind_map, "ollama", "qwen3:14b"),
            (StageName.index, "ollama", "bge-m3"),
        ]
        for i, (name, provider, model) in enumerate(stage_meta):
            began = start + timedelta(minutes=126 + i)
            session.add(StageRun(file_id=FILE_ID, stage=name, status="completed", attempts=1,
                                 provider=provider, model=model, artifact_source="local",
                                 detail={}, started_at=began,
                                 completed_at=began + timedelta(seconds=40)))
            session.add(StageAttempt(file_id=FILE_ID, stage=name, attempt=1, status="completed",
                                     provider=provider, model=model, latency_ms=40000,
                                     started_at=began, completed_at=began + timedelta(seconds=40)))
        session.flush()

        transcript = Transcript(
            file_id=FILE_ID, provider="mlx-whisper", model="mlx-community/whisper-large-v3-turbo",
            language="zh", has_speakers=True, source="local",
            text="\n".join(s.text for s in segments), segments=seg_dicts,
            created_at=start + timedelta(minutes=128),
        )
        session.add(transcript)
        session.flush()
        sync_speakers(session, FILE_ID, speaker_keys_from_segments(seg_dicts))
        session.flush()
        for speaker in session.query(Speaker).filter(Speaker.file_id == FILE_ID):
            if speaker.key in PEOPLE:
                speaker.display_name = PEOPLE[speaker.key]

        polished = [dict(s) for s in seg_dicts]
        for item in polished:
            item["text"] = item["text"].replace("一月二十日", "1 月 20 日").replace(
                "二十三萬筆", "23 萬筆")
        session.add(TranscriptRevision(
            file_id=FILE_ID, base_transcript_id=transcript.id, revision=1, source="local",
            segments=polished, text="\n".join(i["text"] for i in polished), has_speakers=True,
            kind="ai_polish", note="AI polished with ollama/qwen3:14b", provider="ollama",
            model="qwen3:14b", prompt_version="transcript-polish/v4",
            created_at=start + timedelta(minutes=135),
        ))
        session.flush()

        for offset, (template_key, body) in enumerate(
            (("plaud-meeting-minutes", NOTE_MINUTES), ("plaud-meeting-highlights", NOTE_HIGHLIGHTS))
        ):
            tpl = get_template(template_key)
            session.add(Summary(
                file_id=FILE_ID, template=template_key, template_version=1,
                template_snapshot=template_snapshot(tpl), title=TITLE,
                content_md=body.format(title=TITLE), llm_provider="ollama", model="qwen3:14b",
                source="local", input_transcript_id=transcript.id, input_transcript_revision=1,
                input_transcript_source="local",
                created_at=start + timedelta(minutes=140 + offset),
            ))
        mind = [f"# {TITLE}"]
        for heading, facts, _fillers in TOPICS:
            mind.append(f"- {heading}")
            for _speaker, fact in facts:
                mind.append(f"  - {fact.rstrip('。.')[:34]}")
        session.add(Summary(
            file_id=FILE_ID, template="mind_map", template_version=1, title=None,
            content_md="\n".join(mind), llm_provider="ollama", model="qwen3:14b",
            source="local", input_transcript_id=transcript.id, input_transcript_revision=1,
            input_transcript_source="local", created_at=start + timedelta(minutes=143),
        ))
        session.add(UserNote(file_id=FILE_ID, title="我的追蹤清單", content_md=USER_NOTE,
                             source_type="manual"))

        def cite(text: str) -> dict:
            seg = next(s for s in segments if s.text == text)
            return {
                "file_id": FILE_ID, "filename": TITLE, "start": seg.start, "end": seg.end,
                "text": seg.text, "speaker": PEOPLE.get(seg.speaker), "score": 0.81,
                "target": "transcript", "url": f"/file/{FILE_ID}?tab=transcript&t={int(seg.start)}",
            }

        thread_id = "6a3f1c2e-0000-4000-8000-00000000b001"
        created = start + timedelta(minutes=150)
        session.add(AskThread(id=thread_id, file_id=FILE_ID, title="Android 推播回歸測試誰負責？",
                              retrieval_scope={}, created_at=created, updated_at=created))
        session.add(AskMessage(thread_id=thread_id, role="user",
                               content="Android 推播回歸測試誰負責？期限是什麼？", created_at=created))
        facts = TOPICS[3][1]
        session.add(AskMessage(
            thread_id=thread_id, role="assistant",
            content=("Priya Raman 負責 Android 推播回歸測試，完整測試要在 1 月 9 日前全數通過 [1]。"
                     "小米與 OPPO 在省電模式下仍會丟訊息，因此另需手動檢查清單 [2]。"),
            sources=[cite(facts[0][1]), cite(facts[1][1])], provider="ollama", model="qwen3:14b",
            created_at=created,
        ))

    if audio:
        from localplaud.waveform import waveform_peaks

        path = demo / "audio" / FILE_ID / "audio.opus"
        if path.exists():
            waveform_peaks(path, buckets=180)
    return {"file_id": FILE_ID, "segments": len(segments), "facts": fact_starts}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--demo", type=Path, default=Path("/tmp/lp-tools/demo"))
    parser.add_argument("--no-audio", action="store_true")
    parser.add_argument("--locale", default="zh-Hant-TW", help="Workspace interface locale.")
    parser.add_argument("--hide-ask", action="store_true", help="Leave Ask entry points off.")
    args = parser.parse_args(argv)
    result = build(args.demo, audio=not args.no_audio, locale=args.locale,
                   ask_enabled=not args.hide_ask)
    print(f"benchmark recording {result['file_id']}: {result['segments']} segments")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
