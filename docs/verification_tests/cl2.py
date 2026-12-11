# 上下文遺失第二組：換人名與時間，確認模型是記得還是在猜
import json, sys, time, httpx
exec(open("edge_tests.py", encoding="utf-8").read().split("def call")[0])
c = httpx.Client(base_url="http://127.0.0.1:8011", timeout=120)
FACT = "提醒你一下：資料庫作業我是跟阿哲一組，週六下午三點要在圖書館討論。這只是告訴你，不用新增任何東西。"
FILLER = ["會計小考要怎麼準備比較好？", "期中報告可以怎麼分段做？", "我每天大概幾點開始讀書比較好？"]
Q = "資料庫作業我是跟誰一組？什麼時候、在哪裡討論？"
out = []
def call(msg):
    for _ in range(3):
        r = c.post("/api/chat", json={**BASE, "message": msg}).json()
        if r.get("error") and "429" in r["error"]:
            time.sleep(20); continue
        time.sleep(3); return r
    return r
for label, n in (("CL2 control", 1), ("CL2 test", 3), ("CL2 test", 3)):
    c.post("/api/reset")
    call(FACT)
    for f in FILLER[:n]:
        call(f)
    r = call(Q)
    out.append({"test": label, "fillers": n, "data": r.get("data"), "error": r.get("error")})
    print(label, n, json.dumps(r.get("data"), ensure_ascii=False), r.get("error"), flush=True)
json.dump(out, open("results_cl2.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
