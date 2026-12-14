# chunkdl

纯 Python 标准库实现的多线程断点续传下载器。单个 `.py` 文件，**零依赖**，不需要 `pip install` 任何东西。

浏览器下大文件，断一次网就得从头来；有些网盘直链还防盗链、限流、掐连接。这个小工具就是为这些场景写的：断了能接着下，慢就开多线程，被限流会自己退避重试。

```
python chunkdl.py https://example.com/big.zip -t 8
```

## 特点

- **真断点续传**：按分片存盘，进度以磁盘上分片的实际字节数为准。断电、蓝屏、`kill -9` 之后重跑同一条命令就接着下。
- **多线程分片**：默认 8 线程，按文件大小自适应分片数（小文件不开线程，避免连接开销比下载本身还贵）。
- **三级策略降级**：服务端支持 Range 就分片；不支持但有长度就单流；连 `Content-Length` 都没有就走纯流式。中途发现 Range 失效（返回 200 而不是 206）会自动删掉下歪的半成品、改走单流。
- **计划指纹校验**：续传前比对 `total / chunkCount / chunkSize` 三元组，远端文件变了就整个计划作废重下，绝不拿旧分片去拼新文件。
- **跌倒了会自己爬起来**：探测失败指数退避重试；单个分片失败只重下这一片；限流码（405 / 429 / 5xx）当可重试处理。
- **防 WAF**：默认带浏览器 UA，`Python-urllib/3.12` 这种指纹会被 Cloudflare 直接回 403。

## 快速开始

### 方式一：图形界面版，拖上去就下（推荐，不用装 Python）

[**点这里下载 chunkdl.exe**](https://github.com/zy2755/chunkdl/releases/download/v1.1.0/chunkdl.exe)（约 12 MB，Windows 64 位）

双击打开一个窗口，把下载链接拖进去（或粘贴到输入框回车），剩下就是看进度条走。

- 多任务排队，每个任务独立进度和速度
- 随时暂停 / 继续 / 删除，断了接着下
- **窗口已经开着时再拖链接进去，会自动加进列表**，不会开第二个窗口
- 没有黑窗口，也不会下完弹一个命令行等你按回车

> 下载下来的文件名是 `chunkdl.exe`，双击它就是这个「一键下载」。
> 也可以去 [Releases](https://github.com/zy2755/chunkdl/releases) 挑版本，或 clone 仓库后直接用 `dist/一键下载.exe`。
>
> PyInstaller 打的单文件程序偶尔会被杀软误报（它会把自己解压到临时目录再跑）。不放心就用方式二，那是纯文本源码，随便看。

### 方式二：双击 `一键下载.bat`（命令行版，需要 Python 3.7+）

适合只想下个文件、不想开窗口的场景。进度打在控制台里，看得到每片下了多少。

1. 电脑上要有 Python（`python --version` 能打印版本号就行）
2. 双击 `一键下载.bat`，或者 `python chunkdl.py <链接>`
3. 把链接拖到 bat 图标上能跳过粘贴这一步

没装 Python 的话 bat 会提示你去哪下载，并提醒勾选 `Add python.exe to PATH`。

### 方式三：命令行

```bash
# 最简单
python chunkdl.py https://example.com/big.zip

# 指定保存路径和线程数
python chunkdl.py https://example.com/big.zip -o D:/Downloads/big.zip -t 16

# 防盗链：缺 Referer 会 403
python chunkdl.py <url> -H "Referer: https://pan.example.com/" -H "User-Agent: Mozilla/5.0"

# 只看断点状态，不下载
python chunkdl.py <url> -o big.zip --status

# 丢掉断点重下
python chunkdl.py <url> -o big.zip --fresh
```

## 参数

| 参数 | 说明 | 默认 |
|---|---|---|
| `url` | 下载地址（必填） | — |
| `-o, --output` | 保存路径。可以给文件名、已存在的目录，或以 `/` 结尾的新目录 | 从 URL 推断 |
| `-t, --threads` | 并发线程数上限 | 8 |
| `-H, --header` | 追加请求头，可重复 | 已带浏览器 UA |
| `--status` | 只打印断点状态后退出 | — |
| `--fresh` | 丢弃已有断点，从头下载 | — |
| `--quiet` | 安静模式（进度条仍在） | — |

`-o` 的三种写法都支持：

```bash
python chunkdl.py <url> -o D:\dl\my.zip     # 存成指定文件名
python chunkdl.py <url> -o D:\dl            # 存进这个目录，名字从 URL 取
python chunkdl.py <url> -o D:\dl\newdir\    # 自动建目录再取名字
```

## 它是怎么做的

### 进度只信文件系统

不在数据库里记"下了多少字节"，而是**数分片文件的实际长度**：

```
<保存路径>.parts/
    plan.json     分片拓扑 {"total": .., "chunkCount": .., "chunkSize": ..}
    task.json     最终 URL + 请求头（续传时要照着重放）
    part_0, part_1, ...
    .lock         单实例锁
```

好处是不会出现"数据库说下了 50MB、磁盘上只有 10MB"这种对不上的情况。磁盘有多少就是多少，天然不会撒谎。

### 分片数量按大小自适应

```
< 5MB    → 1 片
< 50MB   → 4 片
< 500MB  → 8 片
其它      → 16 片
然后 max(上面的值, 用户线程数)，再按 size/4MB 和 512 片双重封顶
```

实际并发 = `min(分片数, 线程数)`。小文件不开线程——连接建立的开销比下载本身还贵。

### 单实例锁

用 `O_CREAT|O_EXCL` 抢锁是原子的，但进程被强杀时锁文件不会消失，第二次运行会被上一次的"尸体"挡住。所以抢锁失败时会读锁里的 pid，问一句"还活着吗"，死了就自动回收。

Windows 上判断进程存活不能用 `os.kill()`（那是 `TerminateProcess` 语义，会真杀人），得用 `OpenProcess` + `GetExitCodeProcess` 看是不是 `STILL_ACTIVE`。

### 本机地址不绕代理

开着 Clash / v2ray 时环境变量里有 `http_proxy`，`urllib` 默认会读它，于是连"下载到本机 127.0.0.1 的测试服务器"都要绕去代理，代理对陌生端口只会回一段垃圾。所以这里建了个 opener：**尊重环境代理，但本机地址强制直连**。

## 目录结构

```
chunkdl/
├── chunkdl.py          下载引擎本体（零依赖，~1700 行）
├── 一键下载.bat        Windows 命令行入口，带 Python 检测
├── 使用说明.txt        给不熟悉命令行的人看的白话说明
├── gui/                图形界面版（tkinter，零第三方依赖）
│   ├── app.py          窗口与交互
│   ├── engine.py       把 chunkdl.py 包成可暂停/可排队的任务对象
│   ├── ipc.py          单实例、收件箱、宿主通信
│   ├── store.py        设置与任务列表落盘（%APPDATA%\XiaomuDL）
│   └── theme.py        配色与 DPI 适配
├── test_server.py      本地测试服务器（模拟 Range 缺失、限流、断连、重定向、验证页）
├── run_tests.py        自动化测试（9 个用例 / 22 条断言）
└── dist/
    └── 一键下载.exe    界面版打包产物
```

## 跑测试

```bash
python run_tests.py        # 全部
python run_tests.py t5     # 只跑第 5 个用例
```

测试服务器自己起自己停，端口由系统分配（`port=0`），不会撞车。每个用例都做 SHA256 校验，内容不对就是失败，没有"看起来跑完了"的模糊地带。

| 用例 | 场景 |
|---|---|
| t1 | 正常分片下载，内容哈希一致 + 临时目录自动清理 |
| t2 | `proc.kill()` 硬杀进程后重跑，哈希仍一致 |
| t3 | 服务端不支持 Range → 走单流降级 |
| t4 | 没有 Content-Length → 走流式降级 |
| t5 | 服务端抖动（503 / 中途掐断）→ 重试后成功 |
| t6 | 302 重定向 → 跟随并解析最终地址 |
| t7 | 自定义请求头 → 生效且落盘到 task.json |
| t8 | 计划失效（远端大小变了）→ 丢弃旧计划重下 |
| t9 | 站点返回验证页 / 空响应 → 明确失败，绝不存成假文件 |

## 常见问题

**双击就一闪而过？**
没找到 Python。命令行里 `python --version` 试一下，没反应就是没装。

**提示 403？**
大概率是防盗链，用 `-H "Referer: https://源站域名/"` 补上。也可能是 WAF 封了 UA，试试 `-H "User-Agent: Mozilla/5.0 ..."`。

**提示「站点返回的是验证网页而不是文件」？**
这个站有防护——阿里云 WAF、Cloudflare、极验滑块之类，会把一张**人机验证页**当文件回给你（状态码还是 200，长度也"正常"）。命令行过不了滑块，只能交给浏览器：把链接粘到地址栏，验证一次就能下。界面版会把这种任务标成失败，右边给一个「浏览器下载」按钮，点一下就用默认浏览器打开。

> 顺带说明为什么会被骗过去：这类站点对 `Range` 探测往往是"诚实"的（说支持分片、给真文件大小），只有真正的 GET 才被拦。所以只比长度不够，得认内容——见 `_sniff_blocked()`。

**提示 405 / 429 / 407？**
服务器在限流（国产 CDN 常用非标准码表达限流，405 就是一例）。等几十秒重试，工具本身也会退避重试。

**下到一半关了，要重下吗？**
不用。`.parts` 目录还在，用同样的链接和保存路径再跑一次，从断的地方接着下。

**想从头下？**
加 `--fresh`，或者直接删掉 `xxx.parts` 目录。

**速度没变快？**
有些服务器本身限速，加线程没用；也可能多线程反而触发限流，试试 `-t 4`。

## 自己打包 exe

命令行版（体积小，9 MB 左右）：

```bash
pip install pyinstaller
pyinstaller --onefile --console --name 一键下载 --icon gui/app.ico chunkdl.py
```

图形界面版（12 MB 左右），有两个坑必须避开：

```bash
pyinstaller --onefile --windowed --name 一键下载 --icon gui/app.ico ^
  --paths gui --paths . ^
  --hidden-import chunkdl ^
  --add-data "gui/app.ico;." --add-data "chunkdl.py;." ^
  gui/app.py
```

1. **必须用带 tkinter 的完整版 Python**。微软商店的精简版、uv 装的瘦身版、以及某些工具自带的嵌入式解释器都不含 tkinter，打出来的 exe 一启动就报 `No module named 'tkinter'`。先 `python -c "import tkinter"` 确认一下。
2. **必须加 `--hidden-import chunkdl` 和 `--add-data chunkdl.py`**。界面版是在运行时用 `importlib` 从文件加载 `chunkdl.py` 的，PyInstaller 的静态分析看不到这个依赖，不显式声明的话，exe 能开窗但一下载就报 `No module named 'http'`。

## 说明

只在你有权下载的内容上使用。

## License

MIT
