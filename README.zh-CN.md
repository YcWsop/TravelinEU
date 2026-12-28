# TravelinEU

[English](README.md) · 中文

像当地人一样在欧洲旅行：坐公共交通，花小钱，街坊在哪吃就去哪吃。TravelinEU 由一个 **skill** 和一个本地 **MCP 服务器**组成，供 Claude Code 和 Codex 使用。skill 负责判断，包括怎么比较、怎么玩；服务器负责查数据和计算。

## 理念：像本地人一样生活

- **过几天普通日子。** 去街区的菜市、上班族吃的工作日午餐、图书馆、旧书店，坐区域公交。行程跟着当地作息走：午餐时间、周日关门、集市日、回程末班车。
- **不买游客价。** 按店的类型找地方（OpenStreetMap），不看热门排行。紧挨着著名景点的餐饮会被标出来。每到一座城市，先用超市、面包店和午餐套餐的价格定一个本地价格基准，游客价一比就看得出来。店好不好，看当地语言的评价。
- **有准备的即兴。** 不排时刻表，给一页菜单：先列少数必须提前定的事（预约、闭馆日、最后一班车），再按街区列出当天可以现场挑的选项。到了当地问一句“现在去哪”，给你三个此刻开着、来得及回来的地方。
- **路上的账也要算。** 一张 60 欧的机票，如果还要搭上 33 欧的接驳、一晚青旅和凌晨四点出门，就不算便宜。路线按门到门总价、睡眠、可用时间和误车代价来比，也会找出你想不到的走法：先到某个枢纽“垫一下”，或者去两个城镇外的车站坐夜车。
- **休息很重要。** 青旅、民宿和酒店放在一起，按总价和睡眠质量比。单间只比床位贵一点时，通常选单间。

## 构成

```
skill/     SKILL.md 和参考文档：比较方法、当地生活指南（没有代码）
           profile.example.md：个人档案模板，填好的 profile.md 不进 git
server/    MCP 服务器（stdio），所有查询和计算都在这里
           native/tour.cpp：C++ 写的巡游求解器，装了 Visual Studio 的 C++ 工具时由 install.ps1 编译；
           没装就用同一算法的 Python 版，只适合小行程
scripts/   install.ps1：建环境、链接 skill、在 Claude Code 和 Codex 中注册
cache/     下载的数据、查过的结果和机票快照（不进 git，两个客户端共用）
tests/     test_offline.py：离线测试；smoke_mcp.py：用 stdio 启动服务器，逐个实调工具
```

| 工具 | 回答什么 | 数据源 |
|---|---|---|
| `find_place` | 车站、站点、地址、坐标 | [Transitous](https://transitous.org) 地理编码 |
| `plan_journey` | 按时刻表查行程，包括夜车和 FlixBus；`via` 强制经停枢纽 | Transitous（MOTIS 2），不含票价 |
| `reachable_hubs` | N 分钟内从某地能到（或能到达某地）的所有长途枢纽和机场 | Transitous one-to-all + OurAirports |
| `night_trains` | 两端附近的夜车，并核对当天时刻 | [开放夜车数据库](https://github.com/Back-on-Track-eu/night-train-data) + Transitous |
| `nearby_airports` | 半径内有定期航班的机场 | [OurAirports](https://ourairports.com/data/) |
| `scan_flights` | 机场 × 目的地 × 日期网格的单程或往返报价、费用情景、持平价，附 Google Flights 核价链接 | [Kiwi.com MCP](https://www.kiwi.com/en/pages/mcp/)（免密钥） |
| `scan_stays` | 酒店、民宿和青旅报价 | [trivago MCP](https://mcp.trivago.com/docs)（免密钥） |
| `local_places` | 某个时间还开着的市场、书店、面包店、餐馆、免费厕所和饮水点，并标出景点旁的餐饮 | [OpenStreetMap](https://www.openstreetmap.org)（Overpass）+ [opening-hours-rs](https://github.com/remi-dupre/opening-hours-rs) |
| `combine_options` | 已有报价的多段行程里最便宜的可行组合，以及可行组合的总数 | 本地计算 |
| `plan_tour` | 走多个区域的环线、来回或开放终点行程怎么排最好：去哪几座城、各住几晚、哪些当天来回，每省一小时或换掉一站要多花多少 | 本地计算（C++），城际时间来自 Transitous |

## 安装（Windows）

需要 Python 3.10 以上，以及 Claude Code 或 Codex 至少一个。

```powershell
git clone https://github.com/YcWsop/TravelinEU.git
cd TravelinEU
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
.venv\Scripts\python.exe -X utf8 tests\smoke_mcp.py
```

脚本会创建 `.venv`，第一次运行时把 `skill/profile.example.md` 复制成 `skill/profile.md`，把 `~/.claude/skills/travel-local-systems` 和 `~/.codex/skills/travel-local-systems` 链接到 `skill/`，并在两个客户端里注册 `travel` MCP。脚本可以重复运行：移动或改名文件夹后，关掉 Claude 和 Codex，在新位置再跑一次即可。之后开新会话生效。

**你的档案。** 填写 `skill/profile.md`：常住地、出行方式、预算与住宿取舍、兴趣、饮食和节奏。它只留在你的电脑上（不进 git），skill 每次规划前都会读。保留方括号的项会被当作未知，需要时助手再问你。

缓存放在仓库里，不放 AppData。Claude 和 Codex 都是 Windows 应用商店打包的应用，各自看到的 AppData 是私有视图，只有代码旁边的文件夹两边都能看到。

## Transitous 与联系方式

[Transitous](https://transitous.org/api/) 是志愿者维护的免费路线规划服务。它要求每个客户端：

- 在 User-Agent 里写明应用名、版本和**联系方式**（邮箱或网址）；
- 保持低用量：`plan`、`one-to-all` 这类请求每天超过约 720 次，需要先跟他们沟通；
- 注明数据来源 https://transitous.org/sources/ 和 OpenStreetMap；
- 不做商业用途，客户端源码以开源许可证公开。

服务器会发送 `TravelinEU/<版本> (personal non-commercial)`，并在本地把重请求限制在每天 300 次以内（`TRAVEL_MCP_TRANSITOUS_DAILY_LIMIT`）。Transitous 和 Kiwi 在整台电脑上同时最多各 3 个请求，几个会话一起开也不会超。**要不要填联系方式，由每个使用者自己决定**，默认留空：

- 填了：客户端出问题时，Transitous 可以写信提醒，而不是直接封掉。代价是这个地址会出现在他们的服务器日志里。
- 不填：照常能用，但出问题的匿名客户端只能被封。如果请求突然开始失败（被封、403），先加上联系方式试试。

```powershell
claude mcp remove travel -s user
claude mcp add --scope user travel -e TRAVEL_MCP_CONTACT=you@example.org -- "<repo>\.venv\Scripts\python.exe" -X utf8 "<repo>\server\server.py"
```

```toml
# ~/.codex/config.toml
[mcp_servers.travel.env]
TRAVEL_MCP_CONTACT = "you@example.org"
```

TravelinEU 和 Transitous 一样是开源项目，采用 [MIT 许可证](LICENSE)。

## 设计原则

1. **只用免费、官方或开放的数据。** 不用读取浏览器 cookie、绕过网站机器人检测的工具（例如 trvl）。原因有三：这类工具带着你自己的登录会话发请求，出了事被封的是你的账号；所有网站的登录会话会集中在一个第三方程序手里；网站一改防护，它就失效。
2. **开放数据看不到的票价，由人来核。** 地面交通票价（DB、ÖBB、FlixBus、Trenitalia、European Sleeper）都没有开放接口。工具先把几十种走法筛到两三个，助手为每个候选列出运营商、日期、车次与区间、座席或铺位、购票链接和持平价。你报上实际票价后，`combine_options` 重新计算。
3. **模型分工。** 写或改 skill 和服务器代码，用更强的模型（Claude Opus、Codex Astra）。日常规划和查询用 Claude Sonnet（或 Codex Sol 的 Medium 档）。终点开放的搜索、多张已购票互相牵制、途中改线涉及退款，以及买贵的不可退的票之前，请更强的模型复核。

## 数据许可

时刻数据来自 Transitous（见其来源列表）· 地图数据 © OpenStreetMap 贡献者（ODbL）· 夜车数据 © Back-on-Track Europe（ODbL 1.0，内容 DbCL 1.0）· 机场：OurAirports（公有领域）· 机票和住宿报价遵循 Kiwi.com 与 trivago MCP 的条款。

## 许可证

代码和 skill 文本采用 [MIT](LICENSE)。工具获取的数据沿用各自的许可，见上文。
