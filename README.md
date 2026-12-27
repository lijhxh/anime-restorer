# 澄映 · 动漫修复

Windows 本地图片与视频 AI 超分辨率工具，包含网页界面、授权播放页下载、视频修复和拼接流程。源码包含独立的 `crawler/` 组件，不依赖仓库之外的同级项目。

## 功能

- 图片与视频修复：原尺寸、1080P、1440P、4K、自定义长边；支持动漫均衡、动漫精细和写实纹理模型。
- 支持真实处理前的短片预览、任务暂停、断点恢复和自定义输出名称。
- 智能流复制拼接或统一转码；统一流程保留可兼容的音轨、字幕与相关标记，不能可靠保留时明确停止。
- 播放页下载与已上线集数发现；需要验证时由使用者在浏览器中手动完成。
- 模型安装后，本地修复可以离线运行；网页服务默认仅监听本机。

仅对你拥有或获授权的素材使用下载和处理功能。软件不提供付费内容授权，也不承诺任意站点可用。

## 安装与启动

1. 安装 Miniconda / Anaconda，并确保终端能使用 `python`、`conda`。
2. 安装 FFmpeg，将同时包含 `ffmpeg` 和 `ffprobe` 的目录加入 PATH。
3. 如需使用播放页下载，安装 Google Chrome。
4. 双击 `install.bat`，在独立的 `anime-restorer` 环境中安装依赖，并下载校验过的官方 NCNN Vulkan 引擎与模型。
5. 双击 `start.bat`。网页默认地址为 `http://127.0.0.1:8766`，端口占用时自动尝试后续端口。

也可以在项目根目录运行：

```bat
conda run --no-capture-output -n anime-restorer python launch.py
```

保持服务窗口开启；关闭网页不会停止后台处理。安装器需要网络，源码不附带运行环境、模型或 FFmpeg。

## 配置

默认读取 `pipeline.config.example.json`。其中 `crawler_project` 指向本仓库的 `crawler/`，两个解释器字段的 `python` 表示当前运行 CLI 或网页服务的解释器。

需要自定义时，将示例复制为 `pipeline.config.json` 再修改；这个本地文件不应提交。两个解释器也可以配置为使用者自己机器上的完整路径。默认配置不包含账号、Cookies、API 密钥或个人目录。

## 命令行

```bat
conda run --no-capture-output -n anime-restorer python main.py "你获授权访问的播放页网址"
conda run --no-capture-output -n anime-restorer python main.py --local "本地分集目录" --stage restore
conda run --no-capture-output -n anime-restorer python main.py --local "本地分集目录" --stage concat
conda run --no-capture-output -n anime-restorer python main.py "你获授权访问的播放页网址" --stage all
```

本地分集文件应使用 `001.mp4`、`002.mp4` 等明确集号。参数和注意事项见 [统一流程说明](统一流程说明.md)。

## 使用限制

- AI 放大不能保证还原原本已经丢失的细节；不同素材、显卡和模式的质量与耗时不同。
- 不提供 HDR、人脸重绘、上色或 AI 补帧；部分不支持的输入会直接拒绝。
- GPU 修复需要兼容 Vulkan 的设备、模型和足够的显存；缓存与成品需要额外磁盘空间。
- 下载依赖站点页面和授权状态，站点改版、验证或失效链接可能导致失败。
- Windows 上请将项目放在较短的目录中，避免深层目录触发传统长路径限制；若提示无法创建缓存文件，先检查完整路径长度。
- `test-results/`、运行记录及此前本机性能报告未随源码公开；没有用历史测试报告保证你机器上的表现。

## 开发验证

使用已安装依赖的环境，在项目根目录执行：

```bat
python -m unittest discover -s tests -p test_distribution.py -v
python -m unittest discover -s crawler/tests -p test_pipeline.py -v
python -m unittest discover -s crawler/tests -p test_season.py -v
```

爬虫测试使用本机 HTTP 服务和合成媒体，不访问外部播放站点。其他 GPU 与浏览器测试需要额外环境；浏览器测试需要自行安装 Playwright 并配置其模块查找路径。若需要可选的真实素材测试，使用 `ANIME_TEST_MEDIA_DIR` 指向你有权使用的本地测试素材，测试数据不会被提交。

## 目录

- `restore/`：修复 API、任务记录、引擎适配及工作进程。
- `integration/`：下载、修复与拼接的统一流程。
- `crawler/`：播放页解析、正常浏览器会话和下载组件。
- `web/`：中文网页界面。
- `tests/`、`crawler/tests/`：验证脚本。
- `runtime/`、`data/`、`outputs/`：安装或运行后生成，不包含在源码中。

## 第三方组件

推理引擎采用 Real-ESRGAN 与 NCNN Vulkan 实现，相关许可证和来源见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。FFmpeg 由使用者自行安装，未随源码分发。公开源码不表示第三方组件和依赖的许可被替换。
