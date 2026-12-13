# Silksong Save Parser (只读)

解密 `Hollow Knight: Silksong` 存档，导出背包 / 纹章 / 工具 / 猎人日志，可视化 HTML + JSON。**只读，永不回写游戏存档目录。**

## 原理

Team Cherry 存档格式：`.NET BinaryFormatter 头 (22B) + varint 长度 + Base64(AES-256-ECB 密文) + 尾字节 11`，
密钥 `UKu52ePUBwetZ9wNX88o54dnfKRu0T1l`（与一代同）。解出即 JSON：`playerData` + `sceneData`。
Restore Point 是外层再包一层 `saveGameData`。

官方中英文名来自游戏本体 `resources.assets` 里的 TextAsset 语言表（`EN_Tools/ZH_Tools/EN_Journal/ZH_Journal/EN_Bay/...`），
同样是 Base64 + AES-256-ECB 加密的 XML `<entries><entry name=...>`，用 UnityPy 抽出后解密解析。

## 用法

```powershell
pip install pycryptodome UnityPy
# 方式一：用已转储的语言表
python silksong_save.py --loc-dir <loc_dump目录> --out out
# 方式二：直接从游戏本体抽（默认 E:\Steam\steamapps\common\Hollow Knight Silksong）
python silksong_save.py --game-dir "E:\Steam\steamapps\common\Hollow Knight Silksong" --out out
# 方式三：两者都不给时自动找 loc_dump 或默认游戏目录
python silksong_save.py --out out
# 指定存档
python silksong_save.py --save "C:\...\user1.dat" --loc-dir ... --out out
```

输出 `out/report.html`（标签页：物品栏背包 / 纹章 / 工具 / 图鉴 / 委托，委托可点开看条件）和 `out/report.json`。页面背景为官网官方图轮换。图片从 Hollow Knight Wiki 在线解析（可 `--no-images`），缓存默认写 `./images/`。

## 口径说明

- **纹章全集 8 家族**：Hunter（含 Hunter_v2 进化形态）/ Wanderer / Reaper / Warrior(Beast) / Witch / Architect / Shaman / Seafarer（含 Seafarer_v2 进化，DLC）。存档 `ToolEquips` 有 10 条记录（8 家族 + 2 进化形态各自一条），页面按家族嵌套形态显示。当前纹章 `CurrentCrestID` 金边高亮。你的存档是 4 家族（Hunter/Wanderer/Reaper/Warrior）齐，缺 Witch/Architect/Shaman/Seafarer。
- **槽位着色**：红工具（攻击）/ 蓝工具（防御）/ 黄工具（探索）/ 白（丝技能，如 Silk Spear→Silkspear、Thread Sphere→Thread Storm，存档内部名与显示名不同，单独别名表）。空槽虚线，锁槽显示 🔒 Memory Locket。
- **工具分母 62**：语言表 `*_NAME` 去掉纹章/UI 键和 13 个非工具键（地图奖励、成就弹窗等在 Bay 表里，含本作已删除的 Dustpillo 残留字符串）。其中含互斥变体与进化替换款（Curveclaw↔Curvesickle、Claw Mirror↔Mirrors、Druid's Eye↔Eyes、Silkshot 三形态另一处：同一 `SILKSHOT_NAME`），靠存档 `Tools.savedData` 判定已持有。你的存档 19/62（工具计数不含 2 个丝技能）。
- **图鉴分母 266**：本机语言表 `NAME_*` 条目数（含 Sea of Sorrow DLC 新增条目如 Saltspore）。本体 Wiki 说 236 是不含 DLC 的口径，与存档 `EnemyJournalKillData` 按规范化内部键匹配（110 条在档）。`HasBeenSeen` 是日志已查看标记，与击杀数无关；页面“已见”口径为 `HasBeenSeen 或 Kills>0`，生标记单列 `seen_in_journal`。
- **背包**：念珠 `geo`、贝壳碎片 `ShellShards`、丝 `silk/silkMax`、面具 `health/maxHealth`、针等级 `nailUpgrades` → UI 表 `INV_NAME_NAIL{n}`、工具袋/工具包升级、工艺金属（已收集/已花费是两个布尔字段，此存档为 未花费）、跳蚤（`SavedFlea_*` 真值计数）、地图（`Has*Map` 真值计数）。
- **陷阱**：存档 `geo` 字段名沿用一代，实测是念珠数量不是吉欧。`Hunter` 纹章槽位 `IsUnlocked=false` 是存档原样（你用的是 Wanderer），页面照实渲染。图鉴分母里的 Summoned Saviour（`ABYSS_MASS`）是钢铁灵魂专属，普通档永远看不到，图鉴分母含它。

## 已知边界

- 委托（Wish）：存档内部名经别名表映射到 Quests 表的 `MQ_*` / `QUEST_*` 键，取官方中英标题、描述（达成条件）、交付说明和委托人地点；部分前置小记录官方表只有描述没有标题，保留英文原名。点开瓷砖可看条件弹窗。
- 工具颜色为手工查表（红 23 / 蓝 25 / 黄 14，合计 62 含 DLC Trextant 等；红表里的 Dustpillo 已被排除），查不到归为 unknown 单独分组。
- 未在 Mac/Linux/主机（Xbox/PS/Switch）存档上验证，仅 Windows Steam + 已知 AES 格式。
