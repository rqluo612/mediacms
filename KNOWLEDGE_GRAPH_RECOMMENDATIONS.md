# 基础知识图谱推荐

设置 `RECOMMENDATION_STRATEGY=kg`，使用独立算法 `metadata_graph_v1`。统一入口仍是 `files/services/recommendations.py:get_recommended_media()`，推荐列表、自动下一条、签名归因和行为日志沿用现有链路。其他策略的业务规则和缓存不变。

## 关系与计分

使用现有数据库关系，不新增表、图数据库或第三方依赖：

```text
用户 → 历史视频 → 标签 → 候选视频
用户 → 历史视频 → 普通分类 → 候选视频
用户 → 历史视频 → 作者 → 候选视频
```

用户历史合并全部保留的浏览、点赞、当前播放列表收藏，视频去重；点踩优先移除兴趣。重复浏览、点赞、加入多个播放列表不重复增加种子。没有行为权重、时间窗口、衰减、文本相似度或模型训练。

图谱实体使用带类型的数据库主键，如 `(tag, 1)` 与 `(category, 1)` 为不同节点。标签按实体 ID 匹配，不做字符串模糊匹配或同义词推断。每条不同的“历史视频 → 实体 → 候选视频”路径计 1 分，再对全部历史视频累加。

例：种子 A 与候选 B 共享两个标签、一个分类、同一作者，贡献 4 分；另一种子 C 与 B 共享一个标签，再贡献 1 分，总分为 5。排序依次为总分降序、视频 ID 升序；仅正分候选标记为 `KG` / `metadata_graph_v1`。

普通分类指 `is_rbac_category=False` 且 `is_lms_course=False` 的分类，避免将权限组或课程关系用作主题实体。没有标签或普通分类的视频仍可通过作者关系匹配。作者等宽泛关系可能覆盖很多视频，这是此基础版本的已知特点。

## 目录与补齐

种子和候选均要求 `media_type=video`、`state=public`、`is_reviewed=True`、`encoding_status=success`、`listable=True`，与 CONTENT 目录条件一致，并应用媒体详情接口现有的对象读取权限。

候选排除已浏览、点赞、收藏、点踩视频及当前播放视频。即使历史视频现已不合格，也继续排除该交互记录，但不以它生成兴趣路径。当前播放视频若已经在有效历史中仍可作为兴趣种子，本次不会作为候选出现。

KG 候选不足时从同一过滤后的目录热门补齐：views、likes、add_date 降序，最后 ID 升序。补齐标记 `LEGACY` / 空版本，不与 KG 部分重复。耗尽时返回短列表或空列表；匿名、无历史或无匹配时使用相同热门回退。

## 运行方式

每次请求批量读取目录、标签、分类，在内存中建立实体倒排索引并计分。无图谱缓存、Redis 操作、Celery 构建任务、Beat 更新或额外可调参数。元数据和历史更改在下一请求重新计算；浏览/点赞由已有异步行为任务写入，因此行为变化要等待现有 worker 完成写入。

查询次数不随视频数量逐项增加；当前实现加载完整合格目录，适用于现阶段的小目录。规模扩大后可再考虑缓存或数据库侧召回。

行为日志已存在 `KG` 枚举，因此本次无需数据库迁移。环境变量解析沿用现有 RECOMMENDATION_STRATEGY 加载机制；切换策略后应让 web、worker、beat 配置一致。

## 开发环境启用

下列命令供操作者执行。本次开发不会修改真实 `.env` 或重启现有服务。复用已经初始化的数据库、Redis 和本地镜像，保留当前 CONTENT 派生 web 镜像：

```sh
cd /home/lrq/projects/mediacms
docker compose -f docker-compose-dev.yaml -f docker-compose-content-dev.yaml -f docker-compose-kg-dev.yaml config --quiet
docker compose -f docker-compose-dev.yaml -f docker-compose-content-dev.yaml -f docker-compose-kg-dev.yaml up -d --no-deps --force-recreate web celery_worker
```

KG 本身无需 jieba；若没有 content-local 镜像，可省略两条命令中的 `-f docker-compose-content-dev.yaml`，使用已有基础镜像。不要同时使用 association 和 kg 覆盖文件，以免混淆最终配置。重新创建会应用新环境变量，restart 不会刷新 env_file。

切回关联规则时将上述 `docker-compose-kg-dev.yaml` 换成 `docker-compose-association-dev.yaml`，其规则缓存会保留。

生产环境由操作者将 `.env.production` 的 `RECOMMENDATION_STRATEGY` 设为 `kg`，再执行：

```sh
docker compose --env-file .env.production -f docker-compose-prod.yaml config --quiet
docker compose --env-file .env.production -f docker-compose-prod.yaml up -d --no-deps --force-recreate web celery_worker celery_beat
```

## 测试与页面验收

使用一次性容器、唯一临时 PostgreSQL 测试数据库及内存缓存，运行全部推荐与行为兼容测试：

```sh
docker run --rm --network mediacms_default --env-file .env -e TESTING=1 \
  -v /home/lrq/projects/mediacms:/home/mediacms.io/mediacms \
  -w /home/mediacms.io/mediacms --entrypoint /home/mediacms.io/bin/python \
  mediacms/mediacms-dev:content-local tests/run_recommendation_tests.py
```

只跑 KG 时在末尾增加 `tests.services.test_knowledge_graph_recommendations`。测试覆盖路径计数、类型隔离、多种子、去重、点踩、目录和权限过滤、分类排除、稳定排序、热门补齐、耗尽、实时更新、查询次数、策略环境加载、列表/自动下一条及 KG/LEGACY 签名播放归因。

页面验收使用历史较少的测试账号，观看或点赞有标签/分类的视频 A，等待已有行为任务写入后打开推荐页。确认关联候选排在前面，已交互视频不出现。检查推荐响应、详情的 `autoplay_next` 或播放记录：

```json
{"algorithm_id": "KG", "algorithm_version": "metadata_graph_v1", "recommendation_rank": 1}
```

`LEGACY` 表示热门补齐；历史很多时可能没有未交互的 KG 候选，不能仅凭 LEGACY 判断策略未生效。

本地数据的具体示例：新测试账号观看《咖啡拉花》（`/view?m=upload-9eb8622df11a5c66b5baa788f2269a49`）后再打开推荐页。在只包含该种子的内存模拟中，《享受咖啡》以 4 条共享实体路径排在首位。现有账号若已观看候选，该视频会被排除，实际首条可能不同。此示例仅用实际元数据做只读模拟，没有修改真实用户历史。
