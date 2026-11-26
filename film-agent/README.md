# 散角龙电影制作入口

整部电影在 DSW 通过 `scripts/dsw_film_agent.py start-film` 提交。Readify 制作对话和本地 `scripts/start_dsw_film_project.py` 都调用这个命令。本地入口额外登记影片、素材和 OpenFilm 工程的回传。两者使用同一电影项目编号、队列和产物账本。入口支持从原著、新版或已通过的台本开始，保留宣传片、单故事和全书长片的原有规格。

`film_studio.py` 提供制作清单、审看、放映和版本查阅。`dispatch_dsw_film_batch.py`、`start-shot-flow` 和剪辑、同期声、定点返修工具处理具体镜头，也提交到同一队列。旧剪辑和已绑定素材可按原项目续用。SceneWeave 台本、Lotus 宣传片、程序镜头、独立审稿和原片证据通过相应制作阶段使用。实验脚本及 Morpho overlay 可用于研究和准备素材。

DSW 运行目录为 `/mnt/AIRSSD/user_workspace/liaolin2/morpho-personal/film-agent`。运行代码位于 `code/`。模型、队列数据库、原著、任务产物和发布记录由服务器工作目录管理。Morpho 网页适配依赖原项目的 `generation_queue` 等运行接口。模型路由、审片取证和其他通用工具从 DSW 个人工作区的 `media_harness_shared` 导入。现有项目按已登记的版本与证据续跑，发布后通过 Readify 制作室查看。