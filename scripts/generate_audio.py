#!/usr/bin/env python3
"""
AuTri Quiz — Trình tạo giọng đọc AI tối ưu (VieNeu-TTS)
- Hỗ trợ chế độ TEST (tạo 3 câu vào thư mục test_output/ để tải nghe thử, không đẩy vào Git)
- Hỗ trợ chế độ FULL: in tiến độ từng câu, tự lưu (git push) mỗi 30 câu, tự bỏ qua câu đã có
- Tự động dọn sạch thư mục audio/<giong-cu>/ khi bạn xóa file giọng mẫu trong voice/
"""

import argparse
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from vieneu import Vieneu

ROOT = Path(__file__).resolve().parent.parent
VOICE_DIR = ROOT / "voice"
DATA_DIR = ROOT / "data"
AUDIO_DIR = ROOT / "audio"
TEST_DIR = ROOT / "test_output"

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}
LETTERS = ["A", "B", "C", "D", "E", "F"]
SPOKEN_LETTERS = ["A", "Bê", "Xê", "Đê", "E", "Ép"]


def hash_text(text: str) -> str:
    """FNV-1a 32-bit unsigned base36 — khớp 100% với hàm hashText() trong index.html."""
    utf16 = text.encode("utf-16-le")
    h = 2166136261
    for i in range(0, len(utf16), 2):
        code_unit = utf16[i] | (utf16[i + 1] << 8)
        h ^= code_unit
        h = (h * 16777619) & 0xFFFFFFFF
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    if h == 0:
        return "0"
    out = []
    while h > 0:
        h, rem = divmod(h, 36)
        out.append(chars[rem])
    return "".join(reversed(out))


def slugify_voice(stem: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_")
    return slug or "voice"


def clean_speech_text(text: str) -> str:
    t = str(text or "")
    t = re.sub(r"\[AI\]\s*", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\(\s*tr\.?\s*\d+[^)]*\)", "", t, flags=re.IGNORECASE)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def is_boilerplate_explanation(exp: str) -> bool:
    t = clean_speech_text(exp)
    return (not t) or bool(re.match(r"^đáp án đúng được xác định theo tài liệu là", t, flags=re.IGNORECASE))


def resolve_answer_indices(q: dict) -> list[int]:
    opts = q.get("options") or []
    raw_ans = q.get("answer")
    letter_map = {ch: idx for idx, ch in enumerate(LETTERS)}

    def parse_one(tok):
        if isinstance(tok, int) and 0 <= tok < len(opts):
            return tok
        if isinstance(tok, str):
            u = tok.strip().upper()
            if u in letter_map and letter_map[u] < len(opts):
                return letter_map[u]
            if u.isdigit():
                val = int(u)
                if 0 <= val < len(opts):
                    return val
        return None

    if isinstance(raw_ans, list):
        res = [v for v in (parse_one(t) for t in raw_ans) if v is not None]
        return sorted(set(res)) or [0]
    one = parse_one(raw_ans)
    return [one] if one is not None else [0]


def build_speech_texts(q: dict) -> tuple[str, str]:
    question = clean_speech_text(q.get("question", ""))
    options = [clean_speech_text(o) for o in (q.get("options") or [])]
    correct_idxs = resolve_answer_indices(q)
    correct_letters = [SPOKEN_LETTERS[i] if i < len(SPOKEN_LETTERS) else str(i + 1) for i in correct_idxs]
    correct_texts = [options[i] for i in correct_idxs if i < len(options)]

    opt_parts = [f"Phương án {SPOKEN_LETTERS[i] if i < len(SPOKEN_LETTERS) else i + 1}: {o}" for i, o in enumerate(options)]
    q_text = f"{question}. " + ". ".join(opt_parts)

    is_neg = bool(re.search(
        r"tìm\s*(đáp\s*án|phương\s*án|câu|ý|luận\s*điểm)\s*(sai|không\s*đúng|không\s*chính\s*xác)|đâu\s*không\s*phải|luận\s*điểm\s*nào.*sai|chọn\s*(đáp\s*án|ý|phương\s*án)\s*sai",
        q.get("question", ""),
        flags=re.IGNORECASE,
    ))
    is_all_wrong = any(
        re.search(r"đều\s*sai|không\s*có\s*(đáp\s*án|phương\s*án|ý\s*nào)|không\s*đáp\s*án\s*nào\s*đúng", ct, flags=re.IGNORECASE)
        for ct in correct_texts
    )
    letter_str = " và ".join(correct_letters)

    if is_neg:
        a_text = f"Ý sai cần chọn là phương án {letter_str}: {'. '.join(correct_texts)}"
    elif is_all_wrong:
        a_text = f"Không có phương án nào đúng, chọn phương án {letter_str}: {'. '.join(correct_texts)}"
    elif len(correct_letters) > 1:
        a_text = f"Các đáp án đúng là phương án {letter_str}: {'. '.join(correct_texts)}"
    else:
        a_text = f"Đáp án đúng là phương án {letter_str}: {'. '.join(correct_texts)}"

    exp = q.get("explanation", "")
    if exp and not is_boilerplate_explanation(exp):
        a_text += ". Giải thích: " + clean_speech_text(exp)

    return q_text, a_text


def load_all_questions() -> list[dict]:
    if not DATA_DIR.exists():
        return []
    seen = set()
    questions = []
    for json_path in sorted(DATA_DIR.rglob("*.json")):
        if json_path.name.lower() == "manifest.json":
            continue
        try:
            raw = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[WARN] Bỏ qua file lỗi {json_path}: {e}", flush=True)
            continue
        items = raw.get("questions") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            q_str = str(item.get("question") or "").strip()
            opts = item.get("options")
            if not q_str or not isinstance(opts, list) or len(opts) < 2:
                continue
            q_hash = hash_text(q_str)
            if q_hash not in seen:
                seen.add(q_hash)
                item["_hash"] = q_hash
                questions.append(item)
    return questions


def prepare_ref_wav(src_path: Path, tmp_dir: Path) -> Path:
    out_wav = tmp_dir / f"ref_{slugify_voice(src_path.stem)}.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src_path), "-t", "8", "-ac", "1", "-ar", "24000", str(out_wav)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return out_wav


def wav_to_mp3(wav_path: Path, mp3_path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(wav_path), "-ac", "1", "-b:a", "48k", str(mp3_path)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def write_voices_manifest(voice_files: list[Path], total_q: int) -> None:
    manifest = []
    for vf in voice_files:
        vid = slugify_voice(vf.stem)
        dname = vf.stem.replace("_", " ").replace("-", " ").strip() or vid
        manifest.append({"id": vid, "name": dname, "count": total_q})
    (AUDIO_DIR / "voices.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def cleanup_removed_voices(active_ids: set[str]) -> bool:
    removed_any = False
    if not AUDIO_DIR.exists():
        return False
    for sub in AUDIO_DIR.iterdir():
        if sub.is_dir() and sub.name not in active_ids:
            print(f"[CLEANUP] Xóa thư mục giọng cũ không còn trong voice/: {sub.name}", flush=True)
            shutil.rmtree(sub, ignore_errors=True)
            removed_any = True
    return removed_any


def git_checkpoint_push(message: str) -> None:
    try:
        subprocess.run(["git", "add", "-A", "audio/"], check=True, cwd=ROOT)
        diff = subprocess.run(["git", "diff", "--staged", "--quiet"], cwd=ROOT)
        if diff.returncode == 0:
            return
        subprocess.run(["git", "commit", "-m", message], check=True, cwd=ROOT)
        subprocess.run(["git", "pull", "--rebase", "--autostash"], cwd=ROOT)
        subprocess.run(["git", "push"], check=True, cwd=ROOT)
        print(f"[GIT] Đã lưu tự động lên GitHub: {message}", flush=True)
    except Exception as err:
        print(f"[WARN] Bỏ qua lỗi git checkpoint (sẽ thử lại ở bước sau): {err}", flush=True)


def init_tts(model_mode: str):
    print(f"[INIT] Đang khởi tạo VieNeu-TTS (chế độ: {model_mode})...", flush=True)
    if model_mode and model_mode != "default":
        try:
            return Vieneu(mode=model_mode)
        except Exception as e:
            print(f"[WARN] Không khởi tạo được mode='{model_mode}' ({e}), dùng mặc định.", flush=True)
    return Vieneu()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["full", "test"], default="full")
    parser.add_argument("--limit", type=int, default=3, help="Số câu khi chạy chế độ test")
    parser.add_argument("--model", default="v3nano", help="v3nano (nhanh trên CPU) hoặc v3turbo (chất lượng cao)")
    parser.add_argument("--checkpoint", type=int, default=30, help="Tự lưu lên GitHub sau mỗi N câu mới")
    parser.add_argument("--no-git", action="store_true", help="Không tự git push trong script")
    args = parser.parse_args()

    is_test = args.mode == "test"
    target_root = TEST_DIR if is_test else AUDIO_DIR
    if is_test and TEST_DIR.exists():
        shutil.rmtree(TEST_DIR, ignore_errors=True)
    target_root.mkdir(parents=True, exist_ok=True)

    voice_files = []
    if VOICE_DIR.exists():
        voice_files = [
            p for p in sorted(VOICE_DIR.iterdir())
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        ]

    active_ids = {slugify_voice(vf.stem) for vf in voice_files}
    if not is_test:
        cleaned = cleanup_removed_voices(active_ids)
        if not voice_files:
            print("[INFO] Thư mục voice/ đang trống. Đã dọn audio cũ.", flush=True)
            (AUDIO_DIR / "voices.json").write_text("[]", encoding="utf-8")
            if cleaned and not args.no_git:
                git_checkpoint_push("chore(audio): dọn các giọng đã xóa")
            return

    if not voice_files:
        print("[INFO] Chưa có file giọng mẫu nào trong thư mục voice/.", flush=True)
        return

    questions = load_all_questions()
    if is_test:
        questions = questions[: max(1, args.limit)]
    print(f"[INFO] Chế độ={args.mode.upper()} | Giọng={len(voice_files)} | Câu hỏi={len(questions)}", flush=True)
    if not questions:
        return

    tts = init_tts(args.model)

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        for vf in voice_files:
            voice_id = slugify_voice(vf.stem)
            display_name = vf.stem.replace("_", " ").replace("-", " ").strip() or voice_id
            out_dir = target_root / voice_id
            out_dir.mkdir(parents=True, exist_ok=True)

            ref_wav = prepare_ref_wav(vf, tmp_dir)
            txt_path = vf.with_suffix(".txt")
            ref_text = txt_path.read_text(encoding="utf-8").strip() if txt_path.exists() else None

            generated_since_push = 0
            generated_total = 0
            for idx, q in enumerate(questions, start=1):
                q_hash = q["_hash"]
                prefix = f"cau_{idx:02d}_{q_hash}" if is_test else q_hash
                q_mp3 = out_dir / f"{prefix}_q.mp3"
                a_mp3 = out_dir / f"{prefix}_a.mp3"
                if q_mp3.exists() and a_mp3.exists():
                    continue

                t0 = time.time()
                q_text, a_text = build_speech_texts(q)
                kwargs = {"ref_audio": str(ref_wav), "denoise": True}
                if ref_text:
                    kwargs["ref_text"] = ref_text

                try:
                    if not q_mp3.exists():
                        raw_q = tts.infer(text=q_text, **kwargs)
                        tmp_q = tmp_dir / f"{q_hash}_q.wav"
                        tts.save(raw_q, str(tmp_q))
                        wav_to_mp3(tmp_q, q_mp3)
                        tmp_q.unlink(missing_ok=True)

                    if not a_mp3.exists():
                        raw_a = tts.infer(text=a_text, **kwargs)
                        tmp_a = tmp_dir / f"{q_hash}_a.wav"
                        tts.save(raw_a, str(tmp_a))
                        wav_to_mp3(tmp_a, a_mp3)
                        tmp_a.unlink(missing_ok=True)

                    dt = time.time() - t0
                    generated_total += 1
                    generated_since_push += 1
                    print(f"[{voice_id}] Xong câu {idx}/{len(questions)} ({dt:.1f}s) — mới tạo: {generated_total}", flush=True)

                    if not is_test and not args.no_git and generated_since_push >= args.checkpoint:
                        write_voices_manifest(voice_files, len(questions))
                        git_checkpoint_push(f"chore(audio): lưu tiến độ {voice_id} ({idx}/{len(questions)})")
                        generated_since_push = 0
                except Exception as err:
                    print(f"[WARN] Lỗi câu {idx} ({q_hash}) giọng {voice_id}: {err}", flush=True)

            print(f"[DONE] Giọng '{display_name}' ({voice_id}): tạo mới {generated_total} câu.", flush=True)

    if not is_test:
        write_voices_manifest(voice_files, len(questions))
        if not args.no_git:
            git_checkpoint_push("chore(audio): hoàn tất cập nhật giọng đọc AI")
        print("[SUCCESS] Đã hoàn tất và cập nhật audio/voices.json!", flush=True)
    else:
        print("[SUCCESS] Đã tạo xong file nghe thử trong thư mục test_output/!", flush=True)


if __name__ == "__main__":
    main()
