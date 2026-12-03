"""按员工可见听记读取钉钉生成的纪要与完整逐字稿。"""

from app.dingtalk.employee.cli import DwsContentError, identifier, objects, page_cursor, source_date


def paragraph_text(raw):
    # 优先采用完整段落；只有段落没有正文时才拼接其按源顺序返回的下级句子或词。
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, dict):
        raise DwsContentError("DWS_TRANSCRIPT_PARAGRAPH_INVALID")
    for key in ("text", "paragraph", "content", "sentence", "word"):
        if isinstance(raw.get(key), str):
            return raw[key]
    for key in ("sentences", "sentenceList", "words", "wordList"):
        parts = raw.get(key)
        if isinstance(parts, list) and parts:
            return "".join(paragraph_text(part) for part in parts)
    raise DwsContentError("DWS_TRANSCRIPT_PARAGRAPH_INVALID")


def project_segment(raw):
    start, end = raw.get("startMs"), raw.get("endMs")
    if not (type(start) is int and type(end) is int and 0 <= start <= end):
        start, end = None, None
    speaker = next((raw[key] for key in ("speakerNick", "speakerName", "nickName", "subSpeakerNickname", "speakerId")
                    if raw.get(key) and isinstance(raw[key], (str, int))), None)
    return {"text": paragraph_text(raw), "speaker": str(speaker) if speaker is not None else None,
            "startMs": start, "endMs": end}


class EmployeeMinutes:
    def __init__(self, call):
        self.call = call

    def _visible(self):
        """分别遍历创建和共享两种目录，各自使用原始游标，不让默认自动翻页预算遗漏听记。"""
        for scope in ("mine", "shared"):
            cursor = None
            seen = set()
            while True:
                args = ["minutes", "+list-" + scope, "--limit", "50"]
                if cursor is not None:
                    args += ["--cursor", cursor]
                data = self.call(args)
                if data.get("scope") != scope or type(data.get("complete")) is not bool:
                    raise DwsContentError("DWS_MEETINGS_INCOMPLETE")
                for item in objects(data.get("minutes")):
                    identity = identifier(item.get("taskUuid"))
                    yield {"id": identity, "title": item.get("title") or identity, "startedAt": source_date(item.get("startTime")),
                           "origin": scope}
                if data["complete"]:
                    break
                cursor = page_cursor(data.get("nextToken"), seen)

    def meetings(self):
        items = {}
        for item in self._visible():
            items.setdefault(item["id"], item)
        return {"items": list(items.values()), "complete": True, "nextCursor": None}

    def _transcript(self, task):
        segments, seen_pages, known = [], set(), {}
        cursor = None
        while True:
            args = ["minutes", "+transcript", "--id", task, "--direction", "0", "--single-page"]
            if cursor is not None:
                args += ["--cursor", cursor]
            data = self.call(args)
            if data.get("taskUuid") != task or data.get("direction") != "0" or type(data.get("complete")) is not bool:
                raise DwsContentError("DWS_TRANSCRIPT_INCOMPLETE")
            for raw in objects(data.get("paragraphList")):
                segment = project_segment(raw)
                identity = raw.get("paragraphId")
                if identity is not None:
                    if identity in known:
                        if known[identity] != segment:
                            raise DwsContentError("DWS_TRANSCRIPT_CHANGED", 409)
                        continue
                    known[identity] = segment
                segments.append(segment)
            if data["complete"]:
                return segments
            cursor = page_cursor(data.get("nextToken"), seen_pages)

    def meeting_part(self, task_id, part):
        meeting = next((item for item in self._visible() if item["id"] == task_id), None)
        if meeting is None:
            raise DwsContentError("DWS_MEETING_NOT_VISIBLE", 404)
        result = {**meeting, "part": part, "text": "", "segments": [], "state": "AVAILABLE"}
        if part == "summary":
            # 快捷 detail 会把“成功但尚无纪要”的空对象包装成失败。读取源端摘要才能区分待生成和结构异常。
            data = self.call(["minutes", "get", "summary", "--id", task_id])
            if isinstance(data.get("result"), dict) and "result" in data["result"]:
                data = data["result"]
            summary = data.get("result")
            if summary == {} and data.get("success") in (True, "true"):
                result["state"] = "WAITING_SOURCE"
                return result
            if not isinstance(summary, dict) or not isinstance(summary.get("fullSummary"), str):
                raise DwsContentError("DWS_SUMMARY_INVALID")
            result["text"] = summary["fullSummary"]
        elif part == "transcript":
            result["segments"] = self._transcript(task_id)
            result["text"] = "\n".join((str(row["speaker"]) + "：" if row["speaker"] else "") + row["text"] for row in result["segments"])
        else:
            raise DwsContentError("DWS_MEETING_PART_INVALID", 422)
        if not result["text"].strip():
            result["state"] = "WAITING_SOURCE"
        return result
