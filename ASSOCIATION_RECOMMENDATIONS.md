# 独立关联规则推荐

`RECOMMENDATION_STRATEGY=association` 启用 `fp_growth_v1`。CF (`item_cf_v1`)、CONTENT (`tag_text_content_v2`) 保持原业务规则；空策略仍服从原 CF 开关。

## 数据与排序

每个用户一份事务：合并所有保留的浏览、点赞和**当前仍存在**的播放列表收藏，去重并移除该用户点踩的视频。不使用时间窗口、时间衰减或行为权重。挖掘目录与 CONTENT 一致：video、public、is_reviewed=True、encoding_status=success、listable=True。没有有效正向视频的用户不计入事务分母。

项目内实现 FP-Growth，使用 FP-tree 和带计数的条件前缀树，最多挖掘三项频繁项集，生成“1～2 个视频 → 1 个视频”。没有新增第三方算法依赖。

- `ASSOCIATION_MIN_USERS=3`：初始最低支持人数为 3 名不同用户，正整数。
- `ASSOCIATION_MIN_CONFIDENCE=0.5`：初始最低置信度为 0.5，有限值且在 `(0,1]` 内。
- 提升度固定严格大于 1，以整数交叉乘积比较避免边界浮点误差。提升度的后件支持比例以全部非空有效事务为分母。

请求按当前用户历史匹配完整前件。每个候选保留置信度最高的一条命中；相同置信度保留支持人数最多的一条。排序依次为置信度降序、该规则支持人数降序、视频主键升序，不叠加规则分数。

请求重新检查目录条件及媒体接口的对象读取权限，排除浏览、点赞、点踩、播放列表收藏和当前播放视频。当前权限策略允许所有人读取 public 视频，与媒体详情一致。先返回规则命中（`AR` / `fp_growth_v1`），再从合格目录按 views、likes、add_date 降序、ID 升序补齐热门视频（`LEGACY` / 空版本）。两部分去重；耗尽时返回短列表或空列表。列表、自动下一条、签名 token 及行为日志归因复用现有链路。

## 自动更新与故障处理

请求只读取 `recommendations:fp_growth_v1:rules`。首次没有快照（None）时自动提交 `build_association_rules` 到 `long_tasks`，当前请求热门回退。有效空快照 `[]` 不会反复触发冷启动。

提交使用独立 `enqueue-lock`，5 分钟内仅提交一次，包括 broker 故障时的重试节流。`send_task` 保证即使 task_always_eager 开启，也不在请求中挖掘。现有 Celery Beat 每小时整点提交更新（Celery 配置时区），任务只在 association 策略启用时挖掘。

构建使用独立 Redis `build-lock`，原子获取并校验持有者后释放，租期 3600 秒。任务软限制 3000 秒、硬限制 3300 秒，硬杀后锁随租期释放。并发重复任务跳过构建。成功后单次 SET 完整替换规则快照，空模型也完整替换。快照不自动过期；构建/发布异常记录错误并让任务失败，旧规则保留。冷启动失败仍热门回退，5 分钟后请求可再次提交，每小时也会重试。共享 Redis 不可用时请求仍尝试过滤后的数据库热门回退。

部署必须使用共享 django-redis 缓存与同一 broker；LocMemCache 仅供隔离测试。AR 缓存及锁均使用独立命名空间，不清除或覆盖 CF 缓存，不执行 Redis flush。

## 开发环境启用命令

从项目根目录执行，复用已经初始化的数据库、Redis 和基础镜像。以下启动命令供操作者执行，本次实现未启动或重启已有应用服务。覆盖文件同时配置 web 和包含 Beat 的 celery_worker，不需修改实际 `.env`。

```sh
cd /home/lrq/projects/mediacms
# 可选：覆盖默认阈值。
export ASSOCIATION_MIN_USERS=3
export ASSOCIATION_MIN_CONFIDENCE=0.5
docker compose -f docker-compose-dev.yaml -f docker-compose-association-dev.yaml config --quiet
docker compose -f docker-compose-dev.yaml -f docker-compose-association-dev.yaml up -d --no-deps --force-recreate web celery_worker
```

如需保留已有 CONTENT 派生 web 镜像，所有上述 compose 命令在两个 `-f` 之间增加 `-f docker-compose-content-dev.yaml`。AR 无需 jieba，已在基础 worker 镜像验证实际执行。

首次访问 `/api/v1/media?show=recommended` 自动触发构建，无需手工重建缓存。之后只要 Beat 和 long_tasks worker 运行，每小时自动更新。环境变量改变需重新创建 web 和 worker/beat，restart 不会刷新 env_file。阈值变化在下次成功构建后反映到规则。

检查后台进程及构建日志（日志可能含其他任务信息，请勿公开粘贴）：

```sh
docker compose -f docker-compose-dev.yaml -f docker-compose-association-dev.yaml exec celery_worker supervisorctl status
docker compose -f docker-compose-dev.yaml -f docker-compose-association-dev.yaml exec celery_worker tail -n 50 logs/celery_long.log
```

## 生产环境

由操作者在 `.env.production` 配置 `RECOMMENDATION_STRATEGY=association`、`ASSOCIATION_MIN_USERS=3`、`ASSOCIATION_MIN_CONFIDENCE=0.5`，示例已更新。三项服务均经 env_file 加载相同配置，代码通过现有源目录挂载进入三者。compose 显式开启 worker 的 long/short worker 和独立 celery_beat 的 Beat。web、worker、beat 复用 requirements.txt 中已有 Django、Celery、django-redis，无需额外 pip 安装。新部署先按生产文档初始化数据库及基础设施。

```sh
docker compose --env-file .env.production -f docker-compose-prod.yaml config --quiet
docker compose --env-file .env.production -f docker-compose-prod.yaml up -d --no-deps --force-recreate web celery_worker celery_beat
```

## 隔离测试

一次性容器绕过服务启动脚本，不运行迁移服务。runner 创建唯一测试数据库后销毁，使用 LocMemCache，因此测试中的 cache.clear 不会触及部署 Redis。既有 db/redis 需运行；缺少镜像时先按现有 Docker 构建说明构建。

```sh
docker run --rm --network mediacms_default --env-file .env -e TESTING=1 \
  -v /home/lrq/projects/mediacms:/home/mediacms.io/mediacms \
  -w /home/mediacms.io/mediacms --entrypoint /home/mediacms.io/bin/python \
  mediacms/mediacms-dev:content-local tests/run_recommendation_tests.py

# 真实 Redis + Celery 验证：注入合成事务，不写生产数据库。
docker run --rm --network mediacms_default --env-file .env \
  -v /home/lrq/projects/mediacms:/home/mediacms.io/mediacms \
  -w /home/mediacms.io/mediacms --entrypoint /home/mediacms.io/bin/python \
  mediacms/mediacms-dev:latest tests/run_association_worker_smoke.py
```

第二个脚本用随机 UUID 前缀隔离 broker、队列、规则缓存，仅消费隔离命名空间的 long_tasks，最后仅删除该 UUID 前缀键。验证任务提交、worker 执行、FP-Growth、Redis 锁、重复构建跳过、失败保留。默认完整回归包括原 CF、CONTENT、API、行为、上传元数据及转码测试。
