#!/usr/bin/env python3
"""
Tự động tạo file âm thanh MP3 đa giọng bằng VieNeu-TTS cho AuTri Quiz.
- Quét tất cả file giọng mẫu (.wav, .mp3, .m4a, .ogg, .flac) trong thư mục voice/
- Quét tất cả file câu hỏi .json trong thư mục data/
- Xuất audio/<ten-giong>/<hash>_q.mp3 và <hash>_a.mp3 (tự bỏ qua file đã tồn tại)
- Xuất audio/voices.json để index.html tự hiện menu chọn giọng đọc
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from vieneu import Vieneu

ROOT = Path(__file__).resolve().parent.parent
VOICE_DIR = ROOT / "voice"
DATA_DIR = ROOT / "data"
AUDIO_DIR = ROOT / "audio"

AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac"}
LETTERS = ["A", "B", "C", "D", "E", "F"]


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
    correct_letters = [LETTERS[i] if i < len(LETTERS) else str(i + 1) for i in correct_idxs]
    correct_texts = [options[i] for i in correct_idxs if i < len(options)]

    opt_parts = [f"Phương án {LETTERS[i] if i < len(LETTERS) else i + 1}: {o}" for i, o in enumerate(options)]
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
            print(f"[WARN] Bỏ qua file lỗi {json_path}: {e}")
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
    """Chuyển file giọng mẫu sang WAV mono 24kHz và cắt gọn tối đa 8 giây."""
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


def main():
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    voice_files = []
    if VOICE_DIR.exists():
        voice_files = [
            p for p in sorted(VOICE_DIR.iterdir())
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS
        ]

    if not voice_files:
        print("[INFO] Chưa có file giọng mẫu nào trong thư mục voice/. Bỏ qua.")
        (AUDIO_DIR / "voices.json").write_text("[]", encoding="utf-8")
        return

    questions = load_all_questions()
    print(f"[INFO] Tìm thấy {len(voice_files)} giọng mẫu và {len(questions)} câu hỏi trong data/.")
    if not questions:
        return

    tts = Vieneu()
    voices_manifest = []

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)
        for vf in voice_files:
            voice_id = slugify_voice(vf.stem)
            display_name = vf.stem.replace("_", " ").replace("-", " ").strip() or voice_id
            out_dir = AUDIO_DIR / voice_id
            out_dir.mkdir(parents=True, exist_ok=True)

            ref_wav = prepare_ref_wav(vf, tmp_dir)
            txt_path = vf.with_suffix(".txt")
            ref_text = txt_path.read_text(encoding="utf-8").strip() if txt_path.exists() else None

            generated_now = 0
            for idx, q in enumerate(questions, start=1):
                q_hash = q["_hash"]
                q_mp3 = out_dir / f"{q_hash}_q.mp3"
                a_mp3 = out_dir / f"{q_hash}_a.mp3"
                if q_mp3.exists() and a_mp3.exists():
                    continue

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

                    generated_now += 1
                    if generated_now % 10 == 0:
                        print(f"[{voice_id}] Đã tạo {generated_now} câu mới (tiến độ {idx}/{len(questions)})...")
                except Exception as err:
                    print(f"[WARN] Lỗi tạo câu {q_hash} cho giọng {voice_id}: {err}")

            voices_manifest.append({
                "id": voice_id,
                "name": display_name,
                "count": len(questions),
            })
            print(f"[DONE] Giọng '{display_name}' ({voice_id}): tạo mới {generated_now} câu.")

    (AUDIO_DIR / "voices.json").write_text(
        json.dumps(voices_manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print("[SUCCESS] Đã cập nhật audio/voices.json!")


if __name__ == "__main__":
    main()
