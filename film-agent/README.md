# 散角龙电影制作入口

整部电影在 DSW 通过 `scripts/dsw_film_agent.py start-film` 提交。Readify 制作对话和本地 `scripts/start_dsw_film_project.py` 都调用这个命令。本地入口额外登记影片、素材和 OpenFilm 工程的回传。两者使用同一电影项目编号、队列和产物账本。入口支持从原著、新版或已通过的台本开始，保留宣传片、单故事和全书长片的原有规格。

`film_studio.py` 提供制作清单、审看、放映和版本查阅。`dispatch_dsw_film_batch.py`、`start-shot-flow` 和剪辑、同期声、定点返修工具处理具体镜头，也提交到同一队列。旧剪辑和已绑定素材可按原项目续用。SceneWeave 台本、Lotus 宣传片、程序镜头、独立审稿和原片证据通过相应制作阶段使用。实验脚本及 Morpho overlay 可用于研究和准备素材。

DSW 运行目录为 `/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent`。运行代码位于 `code/`。模型、队列数据库、原著、任务产物和发布记录由服务器工作目录管理。Morpho 网页适配依赖原项目的 `generation_queue` 等运行接口。模型路由、审片取证和其他通用工具从 DSW 个人工作区的 `media_harness_shared` 导入。现有项目按已登记的版本与证据续跑，发布后通过 Readify 制作室查看。

## MCP 媒体工具

用同一电影入口的 `film-mcp` 查看 stdio 启动参数与工具合同。现有本地模型状态、草案和异常调度咨询继续使用原工具。电影媒体工具直接调用三条制作线共用的实现，沿用该项目已有的工作区与素材来源。

- `check_tts` 检查实际配音。传入本项目音频和核准原文，按需要补充起止时码和上下文。查看 `result.review` 中的通过或重试建议。
- `probe_audio` 读取音频时长、编码、采样率、声道与真实文件 SHA-256。
- `search_audio_library` 按关键词或素材编号查有声剧持证音效与配乐。
- `audition_audio_library` 将选中的持证录音做成当前电影项目内的短试听，返回源素材许可和指纹。

需要 `workspace` 的调用传电影产物里的 `artifacts/<项目>` 或 Morpho 工作区里 `projects/<项目>` 的绝对路径。电影产物也接受相对运行目录的 `artifacts/<项目>`。音频文件用工作区内的相对路径。素材试听只产生该项目内的审看产物。
