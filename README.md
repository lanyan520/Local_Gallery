# 本地图库 · Local Gallery

> 把电脑里那堆图片文件夹，变成一个能搜、能分类、能顺手改图的瀑布流图库。
> **文件夹结构就是分类结构** —— 不导入数据库、不搬走文件，删掉这个程序你的图还是原样躺在硬盘里。

![macOS 12+](https://img.shields.io/badge/macOS-12%2B-000000?logo=apple&logoColor=white)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![零第三方依赖](https://img.shields.io/badge/%E4%BE%9D%E8%B5%96-%E4%BB%85%E6%A0%87%E5%87%86%E5%BA%93-2ea44f)
![MIT](https://img.shields.io/badge/License-MIT-4c8eda)

[► 使用演示](#-使用演示) · [快速开始](#-快速开始三步) · [使用手册](docs/使用手册.md) · [常见问题](#-常见问题)

---

## 🎬 使用演示

<p align="center">
  <a href="https://github.com/user-attachments/assets/e63a61f9-25ef-445e-b0c4-7ea8616d8de2">
    <img src="docs/poster.jpg" width="900" alt="本地图库界面 · 点击播放 39 秒演示">
  </a>
</p>

<p align="center">
  <b><a href="https://github.com/user-attachments/assets/e63a61f9-25ef-445e-b0c4-7ea8616d8de2">▶ 播放演示（39 秒）</a></b>
  &nbsp;·&nbsp;
  <a href="https://github.com/lanyan520/Local_Gallery/raw/main/guide.mp4">⬇ 下载 guide.mp4（2.5 MB）</a>
  &nbsp;·&nbsp;
  <a href="https://github.com/lanyan520/Local_Gallery/blob/main/guide.mp4">在仓库里看</a>
  <br>
  <sub>建分类 → 上传图片 → 抖音同步下载 → 自动分类 → 遮罩涂抹 → 复制粘贴</sub>
  <br>
  <sub>GitHub 不支持在 README 里内嵌播放器：点封面会在新标签页打开原生播放器，也可以直接下载 2.5 MB 文件离线看。</sub>
</p>

---

## ✨ 能做什么

| | 说明 |
|---|---|
| 🖼 **瀑布流浏览** | 无限滚动 + 懒加载，列数随窗口自适应，滚动时不抢带宽 |
| 🗂 **目录即分类** | `图片目录/一级/二级/三级` 对应导航层级，层级不限，改文件夹名就等于改分类名 |
| 🔍 **秒级搜索** | 文件名、分类名、角色名、提示词一起搜（走 SQLite 索引，不扫盘） |
| ⭐ **珍藏馆** | 跨分类挑图，只打标记不复制文件 |
| ⬆️ **上传入档** | 拖入图片 → 选分类 → 写提示词，落盘并按规则重命名 |
| 📋 **复制文件** | 一键把图片文件（不是图片数据）写进系统剪贴板，Finder / 微信里 ⌘V 直接粘 |
| 🖌 **遮罩涂抹** | 钢笔围选区或圆头画笔涂抹，PS 式取色器选色，合成后直接进剪贴板 |
| 🎵 **抖音同步** | 同步「我的关注」→ 批量下载图文**无水印原图** → 按角色名自动归类 |
| 🏷 **自动分类** | 按文件名匹配二级游戏 / 三级角色，命中不了的进「未分类」，支持别名（如「王者」→ 王者荣耀） |
| 🗑 **直接删除** | 点一下即刻物理删除，不进废纸篓（按钮是红色的，别手滑） |

---

## 🚀 快速开始（三步）

**环境要求**：macOS 12+、Python 3.10+（系统自带或 [python.org](https://www.python.org/) 安装版都行）、Google Chrome（只有抖音同步需要）

```bash
git clone https://github.com/lanyan520/Local_Gallery.git
cd Local_Gallery

# 1) 按 catalog.json 建出分类空目录（首次必做，否则导航是空的）
python3 scripts/init_folders.py

# 2) 启动（默认 http://127.0.0.1:8791）
python3 server.py
```

浏览器打开 <http://127.0.0.1:8791> 就能用了。

也可以直接跑 `./start.sh`（会顺带打开浏览器）；想换端口改 `config.json` 里的 `port`。

---

## 📁 目录结构

```
local-gallery/
├── server.py            HTTP 服务 + 全部接口（仅标准库）
├── indexer.py           目录扫描 / SQLite 索引 / 缩略图（调 macOS 自带 sips）
├── douyin_sync.py       抖音关注列表同步与无水印原图下载（CDP 驱动本机 Chrome）
├── auto_classify.py     按文件名把新图归到对应分类
├── app.js               前端主逻辑（瀑布流、导航、上传、收藏…）
├── mask_editor.js       遮罩涂抹编辑器（独立模块，可单独停用）
├── styles.css / index.html
├── catalog.json         分类名单：一级 → 二级/三级 的完整角色清单（可自由增删）
├── config.json          图片根目录、端口、缩略图尺寸
├── scripts/
│   └── init_folders.py  按 catalog.json 批量建目录
├── data/
│   ├── heroes.json      角色名单（基础）
│   ├── heroes_extra.json角色名单（扩充）
│   └── group_aliases.json 二级分类别名（如 王者 → 王者荣耀）
├── images/               ← 你的图片就放这里（仓库里是空目录）
└── docs/使用手册.md
```

图片目录的实际形状：

```
images/
└── Coser/                     ← 一级分类
    └── 王者荣耀/               ← 二级分类（游戏 / 作品）
        └── 小乔/               ← 三级分类（角色）
            ├── xxx_01.jpg
            └── xxx_01.prompt.txt   ← 上传时填的提示词（可选）
```

> 想放到移动硬盘？点左上角「图片目录 / 切换」，或者改 `config.json` 的 `image_root`（支持绝对路径）。

---

## 🧭 几个设计取舍（用之前值得知道）

- **不复制、不移动你的文件。** 除了「上传」和「删除」，程序只在原位置读图；索引数据库（`.cache/gallery.db`）删了会自动重建。
- **删分类 = 删目录。** 因为目录就是分类，所以「删除分类」会连带删掉里面的图片，界面里有明确警告。
- **缩略图靠 macOS 的 `sips`。** 这是本项目目前唯一的平台绑定；Linux / Windows 需要自己替换缩略图生成逻辑（`indexer.py` 里的 `_make_thumb`）。
- **抖音同步必须有界面浏览器。** 抖音对非浏览器直连一律 403，且 headless Chrome 会跳验证码中间页，所以同步时会真实拉起一个 Chrome 窗口，跑完自动关。

---

## 🙋 常见问题

**Q：导航是空的，一个分类都没有？**
先跑 `python3 scripts/init_folders.py`。分类树是按磁盘上真实存在的目录扫出来的，`catalog.json` 里只有名字不算数。

**Q：我把图片直接拖进 `images/xxx/` 了，页面没反应？**
点右上角 ⟳「重新扫描目录」，或者等几秒自动刷新。

**Q：图片显示「加载失败」？**
缩略图生成失败时会自动降级去加载原图。多半是文件被外部改名/移走了，点右上角刷新重扫。

**Q：抖音同步提示 403 / 验证码？**
先在 Chrome 里正常登录抖音（登录态会被读取），同步时不要动弹出的那个 Chrome 窗口。频繁操作会触发风控，隔一会儿再试。

**Q：能只用图库、不要抖音功能吗？**
可以。不点抖音按钮就不会联网，其他功能全在本机跑。

**Q：会把我上传的东西传到网上吗？**
不会。整个程序只有一个本地 HTTP 服务，除了抖音同步时访问抖音，不向外发任何请求。

---

## ⚠️ 免责声明

- 本仓库**不含任何图片素材、Cookie、账号凭据**。`images/` 是空目录，抖音登录态从你自己的 Chrome 读取，不落在仓库里。
- 抖音同步功能基于浏览器自动化，**仅供备份自己账号关注列表中的公开作品**。请遵守平台用户协议与《著作权法》，不要用于批量搬运、二次分发他人作品。
- 使用本工具产生的任何后果由使用者自行承担。

---

## 📄 许可

[MIT](LICENSE) — 随便改、随便用、随便商用，保留版权声明即可。
