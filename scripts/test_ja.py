#!/usr/bin/env python3
"""Test Japanese translation timing"""
import json, http.client, time, sys

system_msg = """You are a professional automotive headlamp industry translator. Translate Japanese to Chinese.
Output format: each translation on its own line, starting with [N], matching input numbers exactly.
Rules:
1. Translate ALL Japanese words into Chinese. Every single word must be translated.
2. ONLY keep these as-is: numbers, standard codes, industry abbreviations, file names, URLs.
3. Output ONLY the [N] translations. No explanations, no notes, no reasoning."""

# Simulate a batch of 25 Japanese segments
texts = [
    "このシステムは車両の安全を確保するために設計されています",
    "ヘッドライトの光束を調整する必要があります",
    "LEDモジュールの交換は専門業者によって行われる必要があります",
    "この装置は防水仕様ではありません",
    "取扱説明書をよくお読みください",
    "規定値を超える電圧を印加しないでください",
    "点検は定期的に行ってください",
    "異常を発見した場合は直ちに使用を中止してください",
    "この部品は車両用ヘッドランプに使用されます",
    "取り付け方向に注意してください",
    "コネクタの挿抜は慎重に行ってください",
    "配線の損傷がないことを確認してください",
    "温度範囲は-40℃から85℃までです",
    "湿度90%以下の環境で使用してください",
    "振動の多い場所での設置は避けてください",
    "直射日光の当たる場所での保管は避けてください",
    "水や油のかかる場所では使用しないでください",
    "改造や分解は絶対に行わないでください",
    "保証期間内の修理は無償で行います",
    "ご不明な点がありましたらお問い合わせください",
    "この製品は日本国内仕様です",
    "ECE規格に準拠した設計となっています",
    "耐久試験をクリアした製品です",
    "光学設計により高い照度を実現しています",
    "省電力設計によりバッテリー負荷を軽減します",
]

user_lines = ["Translate the following:"]
for i, text in enumerate(texts, start=1):
    user_lines.append(f"[{i}] {text}")
user_msg = "\n".join(user_lines)

payload = {
    "model": "qwen3.5-35b",
    "messages": [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_msg}
    ],
    "temperature": 0.1,
    "max_tokens": 4096
}

body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
headers = {"Content-Type": "application/json", "Host": "模型服务域名:30080"}

conn = http.client.HTTPConnection("模型服务域名", 30080, timeout=90)
t0 = time.time()
conn.request("POST", "/v1/chat/completions", body=body, headers=headers)
resp = conn.getresponse()
data = json.loads(resp.read().decode("utf-8"))
conn.close()
elapsed = time.time() - t0

content = data["choices"][0]["message"].get("content", "")
usage = data.get("usage", {})
finish = data["choices"][0].get("finish_reason", "")

print(f"Elapsed: {elapsed:.2f}s")
print(f"Finish: {finish}")
print(f"Tokens: prompt={usage.get('prompt_tokens')}, completion={usage.get('completion_tokens')}")
print(f"Input chars: {sum(len(t) for t in texts)}")
print(f"Content length: {len(content)} chars")
print(f"Content preview:")
# Print first 500 chars
print(content[:500])
