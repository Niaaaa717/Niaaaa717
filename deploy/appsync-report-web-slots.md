# 早报/晚报网页槽：`/amoo-put` 写白名单 + nginx 读白名单

- 日期：2026-12-03
- 关联：Issue #57（早报/晚报在 APP 里只剩纯文字，改为网页部署后点开看原版排版）
- 改动性质：生产配置增量，已在服务端生效并实测

## 背景

8900 是 AppSync 的静态数据入口，`/file?p=xxx` 直接返回文件本体，HTML 会保留完整排版。
唯一阻塞是两条白名单都只放行了固定的两个 HTML 槽（`index.html`、`life.html`）：

1. **写通道** `/amoo-put` 的文件名白名单（`/opt/appsync/amoo_put.py`，17 个硬编码名）；
2. **读通道** nginx 的 `map $arg_p $appsync_p_ok` 文件名白名单（`/etc/nginx/conf.d/appsync.conf`）。

早报/晚报每天各一份，需要一个每天被覆盖的固定文件名，APP 才能放稳定链接。
本次新增两个固定槽：`premarket.html`（早报）、`evening.html`（晚报）。

## 生产改动（2 处）

### 1. 写入白名单 `/opt/appsync/amoo_put.py`

```diff
     "decisions.json", "weekly.json", "history.json", "index.html", "index.json", "extra.json",
+    "premarket.html", "evening.html",
 }
```

### 2. 读取路由 `/etc/nginx/conf.d/appsync.conf`

```diff
     ~^life\.html$ 1;
+    ~^(premarket|evening)\.html$ 1;  # 2026-12-03: report web slots (read allowlist)
     ~^life_notes\.ndjson$ 1;
```

生效方式：`nginx -t` 通过后 `systemctl reload nginx`；`systemctl restart amoo-put`。

## 为什么两处必须一起改

- 只加写白名单：能写进 `/data/_AppSync`，但公网 `GET /file?p=premarket.html` 仍会被 nginx 的 `map` 以 403 拦掉。
- 只加读白名单：读得到已有文件，但生成端 `POST /amoo-put?p=premarket.html` 会 403，永远写不进去。
- 两处都加后，写 → 读回链路才是完整的。

## 对现有路由的影响

- 两处都是**纯增量**：没有删除、改名或调整原有条目。
- `index.html`、`life.html`、`holdings.html` 以及全部 JSON 白名单逐字未动；`index.html` 仍按原规则豁免 `k`。
- 新槽和 `life.html` 一样要带 `?k=<token>` 读取；写入仍只监听 127.0.0.1:8911 且必须带 `X-Token`，本次改动不放宽鉴权。
- `GET /file?p=probe.html&k=…` 仍为 403，白名单边界不变。

## 验证（2026-12-03 18:43–18:44 CST，生产机实测）

| 检查 | 结果 |
| --- | --- |
| `amoo-put /health` | 200，`read_service=up`，`token_fp=794e27ef`（与改动前一致） |
| `POST /amoo-put?p=premarket.html` + X-Token | 200，`size=120`，返回 sha256 |
| `POST /amoo-put?p=evening.html` + X-Token | 200，`size=120`，返回 sha256 |
| `POST /amoo-put?p=probe-not-allowed.html` | 403 `filename not allowed`（越界仍被拒） |
| `GET :8900/file?p=premarket.html&k=…` | 200，`text/html; charset=utf-8`，120 B，内容与写入一致 |
| `GET :8900/file?p=evening.html&k=…` | 200，`text/html; charset=utf-8`，120 B，内容与写入一致 |
| `GET :8900/file?p=premarket.html`（无 k） | 403（新槽未绕过令牌） |
| `GET :8900/file?p=index.html`（无 k） | 200，85,435 B（原行为不变） |
| `GET :8900/file?p=life.html&k=…` | 200，18,480 B（原行为不变） |
| `GET :8900/file?p=app_data.json&k=…` | 200，9,713 B（原行为不变） |

验证用的 120 B 探针文件已从 `/data/_AppSync` 删除，两个槽现在是「路由开放、文件待生成」状态：
带 `k` 读取返回 404（说明请求已进入读服务，不再被 nginx 403），生成端写入后即为正式页面。

## 回滚

改动前备份（同目录）：

- `/opt/appsync/amoo_put.py.bak_20261203_184313_html_allow`
- `/etc/nginx/conf.d/appsync.conf.bak_20261203_184313_html_allow`

回滚：覆盖回原文件 → `nginx -t && systemctl reload nginx` → `systemctl restart amoo-put`。

## 后续（本次范围外）

- 生成端每天产出早报/晚报后，以固定名 `premarket.html` / `evening.html` 写入（覆盖式，不新增按日期文件）；
- APP 入口加稳定链接：`/file?p=premarket.html&k=<token>`、`/file?p=evening.html&k=<token>`；
- 建议生成端写入前先比对 `/health` 的 `token_fp`，避免旧令牌盲重试。
