# Changelog

## v1.2.13 - 2026-12-18

### Fixed

- 规划时按名称和归属路径定位公司。新公司的隶属关系不明确时先澄清。
- 英文姓名优先建议使用名字作为用户名，遇到重名时增加姓氏。区分模型未配置、连接失败和超时等问题。
- Plan2 界面默认英文。五大模块从规划、补答到执行、恢复和核验沿用原始任务语言。
- 配套 Membership `v2.4-R0.5.5`。升级步骤和已知测试问题见[发布说明](RELEASE_NOTES_v1.2.13.md)。

## v1.2.12 - 2026-12-17

### Added

- Membership 管理助手接入独立模型用途、系统命令库和分阶段 Skill。支持中英文目标、长文、逐意图规划、自然语言补答及任务历史。
- Plan2 支持多行澄清、复制回复、确认执行、失败恢复和结果核验。增加 MongoDB 任务列表索引。

### Fixed

- 修复 Auto 检索选择、跨意图引用、查重遗漏、公司树定位、主次归属、授权歧义和重复写入。补齐成员、角色、资源与权限的读回核验。
- 配套 Membership `v2.4-R0.5.4`。依赖、显式发布步骤和验收限制见[发布说明](RELEASE_NOTES_v1.2.12.md)。

## v1.2.11 - 2026-11-27

### Added

- MCP Router 新增 `document-export.convert_markdown`，将 Markdown 转为 DOCX 或 PDF，并通过 MCP JSON text 返回文件名、MIME 类型和 Base64 内容。Membership 负责业务权限、版本及下载界面。
- 普通和国内 Router 镜像定义加入 LibreOffice Writer、Noto CJK 字体；转换具备输入输出大小、进程并发和转换器执行时间限制，以及独立临时目录和配置。

### Fixed

- Plan2 普通和国内镜像定义使用 Docker DNS 动态解析 Membership 上游地址，避免容器地址变化后继续使用旧地址。

### Verification and limitations

- 合并后相关测试 111 项通过、1 项跳过；Linux ARM64 精简测试镜像验证了 DOCX 编辑往返、可搜索 PDF、样本首页及末页中文显示和模拟超时清理。
- 完整 Router 镜像构建未完成；默认 Python 3.11 镜像、国内镜像、目标环境部署及 Membership 端到端下载尚未验收。见 [发布说明](RELEASE_NOTES_v1.2.11.md)。

## v1.2.10 - 2026-11-26

### Added

- Form MCP 新增只读工具 `form_component_<kind>`，按随镜像发布的 Membership 组件清单 `1.0.0`（固定到 Membership `f2cb409d`）逐组件返回保存类型、格式和可设置属性；可选 `locale`。附清单同步脚本和 pin 文件。
- 十个组件工具的测试（`fb8307a`）和离线注册检查脚本（`c443973`）。
- 同步脚本普通替换失败时恢复原文件；进程在两次替换之间异常中止时可能需要重跑同步。
- 版本区分：Git `v1.2.10`、Form MCP 服务 `2.4.0`、组件清单 `1.0.0`；配套 Membership Workflow `v2.4-R0.4.9-W002`。

### Changed

- Form MCP 服务版本 `2.3.0` → `2.4.0`。`find_forms`、`suggest_form` 不变。

### Verification and limitations

- Membership 表单助手在开发环境的真实浏览器验收（D7）中经 Router 调用了 10 次组件工具，`components.status=USED`。本发布未重新运行测试、构建或部署。
- See [Release Notes — v1.2.10](RELEASE_NOTES_v1.2.10.md).

## v1.2.9 - 2026-11-19

### Merged

- Merged v1.2.8 into local main without conflicts, preserving both local PDF2MD commits (`a8e022d`, `01174c9`) and the remote Workflow MCP features.
- Retained structured organization/role lookup, read-only `find_forms`, and model-free `suggest_form` using Membership validation.

### Fixed

- Added PDF2MD model error classification and propagation for temporary rate limits (`MODEL_RATE_LIMITED`), exhausted quota (`MODEL_QUOTA_EXHAUSTED`), and authentication failures (`MODEL_AUTH_FAILED`).
- Added structured `FORMULA_MAPPING_FAILED` diagnostics with a reason and target index when formula targets cannot be uniquely mapped to source layouts, before model invocation.

### Verification and limitations

- Reviewed the merge diff; all 16 locally changed files and 11 remotely changed files retained their respective parent content. Git diff whitespace checks passed.
- No tests, builds, real-model calls, deployment, or service restarts were performed for this merge/release. CodeGraph status could not open its database; no rebuild was performed.
- End-to-end rate-limit recovery, real-provider behavior, and the merged runtime remain unverified. Earlier release verification does not validate this combined version.
- See [Release Notes — v1.2.9](RELEASE_NOTES_v1.2.9.md).

## v1.2.8 - 2026-11-19

### Added

- Added structured organization and role lookup through Membership MCP, with localized messages and complete directory pagination.
- Added read-only Form MCP `find_forms` and model-free `suggest_form` through the existing MCP Router; suggestions use Membership form schemas and its existing validation.

### Changed

- Replaced the previous Form MCP tools that could not be discovered or called through the Router. Tool requests use the caller identity and tenant supplied through the existing path.

### Verification and limitations

- The Workflow leave scenario exercised these tools through the Router with a model stand-in, real browser, backend and workflow engine; it does not validate real-model output or production deployment.
- Existing Workflow reports record focused tests; the directory tests used a nonstandard local test setup. No full suite or new deployment is claimed by this release.
- See [Release Notes — v1.2.8](RELEASE_NOTES_v1.2.8.md).

## v1.2.7 - 2026-11-07

### Added

- Added authenticated model thinking-capability discovery from bounded official sources, with separate thinking-switch and reasoning-effort evidence, tenant-scoped records, and HTTP acceptance probes.
- Added page object semantic completion and compact references for table queries.

### Changed

- Improved figure and formula semantic descriptions, figure-plate provenance and caption recovery, and preservation of table cell-image semantics and HTML geometry.
- Made page and table-image recovery caller-directed, preserved valid images during partial recovery, and made table-image recovery output budgets configurable.
- Enabled the thinking switch for GLM-4.6V FlashX table queries when explicitly requested; discovered parameters retain an unverified effectiveness status.

### Fixed

- Bound MCP execution to authenticated identity, preserved render DPI, and improved figure reconciliation and table recognition.
- Repaired escaped JSON in page semantic responses and preserved source drawings and table content during recovery.

### Integration and verification

- Membership Docs retains classification, orchestration, recovery decisions, budgets, and document lifecycle; MCP performs bounded requested operations.
- Model discovery distinguishes exact-model evidence, family inference, unknown support, and HTTP acceptance. An HTTP 2xx response does not establish that a thinking setting takes effect.
- The model-capability and PDF2MD focused offline suite passed 256 tests. Real-model checks observed GLM-5.3 Flash `reasoning_effort=high` evidence and HTTP acceptance; GLM-4.6V FlashX automatic discovery remained unknown. Deployment acceptance remains unverified.

## v1.2.6 - 2026-10-31

### Changed

- Added bounded table and cell-image recovery while preserving recognized source content, layout identities, and unresolved diagnostics.
- Improved crop boundary checks and expansion for thin lines and dimensions; retained structured JSON and parse-failure diagnostics.
- Separated provider and per-object recovery budgets, optional formula descriptions, and document-run retention.

### Integration and verification

- Pair with Membership `v2.4-R0.4.2`; classification, Stage 1 persistence, and indexing remain Membership responsibilities.
- Targeted offline regression: 490 passed, 2 failed. The two failures concern expected cell-image missing fields and recovery invocation; their causes remain to be resolved.
- Real ASME selected-page results and remaining full-document performance limitations are documented in [Release Notes — v1.2.6](RELEASE_NOTES_v1.2.6.md).

## v1.2.5 - 2026-10-10

### Added

- Added source-bound calculation-sheet processing, explicit continuation, bounded block OCR/VLM transcription, optional per-formula semantics, and identity-bound PNG extraction.
- Added source-bound complex table queries, evidence-validated object semantic completion, and shared Docs/MCP conversion contract fixtures.
- Added Plan2 Thinking controls and safe provider diagnostics.

### Changed

- Returned classification, semantic orchestration, recovery selection, and request-budget ownership to Membership Docs; conversion tools preserve readable source without implicit business enrichment.
- Made object semantic and table-query operations single-attempt; explicit recovery uses caller-selected regions and engines while preserving source identity, ordering, and complete source on failure.
- Applied shared Thinking policy to MCP requests and retained source content when optional structured processing fails.

### Fixed

- Fixed formula-number and math-delimiter handling, table-cell image recovery, caption recovery, and incomplete-object evidence preservation.
- Fixed MCP WebSocket concurrency and stale connection mapping cleanup, and PDF2MD image module packaging.

### Integration and verification

- Pair with Membership `v2.4-R0.4.0`; callers must explicitly orchestrate classification and semantic processing.
- 943 targeted offline Python tests passed; existing HTTP transport failures and the remote manual script are excluded. Real-model/document, runtime UI, and deployment acceptance remain pending.
- See [Release Notes — v1.2.5](RELEASE_NOTES_v1.2.5.md) for details and validation boundaries.

## v1.2.4 - 2026-09-03

### Added

- Added `description_language` propagation across PDF2MD Enhanced task creation, page processing, OCR/VLM configuration, and single-page structured extraction.
- Added automatic semantic-description language detection when callers do not provide an explicit language.

### Changed

- Updated table, formula, and figure recovery prompts and fallback summaries to preserve the requested description language while retaining source-language titles, labels, values, symbols, and formulas.
- Normalized recovered figure descriptions to plain semantic text and discarded label-only or markup-wrapped descriptions.
- Reduced repetitive external MCP connection and background-reconnect logging while retaining actionable startup failures.

### Fixed

- Fixed semantic descriptions reverting to the wrong language during PDF2MD task processing, recovery, or fallback generation.
- Fixed recovered figure descriptions leaking HTML, XML, Markdown, code fences, or bare figure labels into structured output.

## v1.2.2 - 2026-08-01

### Added

- Added a hardened PDF2MD Enhanced OCR-first page-processing path with structured regression coverage for incomplete or unreliable PDF text.
- Added deployment contracts for container ownership and wheelhouse cache integrity.
- Added the structured-extraction hardening goals-loop plan.

### Changed

- Improved PDF2MD Enhanced page processing so OCR output remains the primary page source and VLM is used only for targeted recovery or semantic enrichment.
- Improved external MCP deployment wiring, stable Compose ownership checks, host routing, and platform-specific wheelhouse cache handling.

### Fixed

- Fixed unsafe text-layer fallback behavior that could discard or corrupt structured page content.
- Fixed deployment cache replacement so a failed dependency download does not destroy a known-good wheelhouse.

## v1.2.1 - 2026-05-20

### Added

- Added MCP Router external-tool engine summary logging for PDF2MD Enhanced results, including `model_calls`, item sources, and VLM runtime metadata when available.
- Added conditional VLM metadata enrichment for `extract_page_tables`: GLM keeps table structure, while VLM fills missing or unreliable table titles and semantic descriptions.

### Changed

- Updated `revise_page_markdown` default prompt to remove page headers, footers, page numbers, and repeated standard-code headers from revised page Markdown.
- Improved single-page table title normalization from GLM/VLM responses, including `table_title`, `tableName`, `table_name`, and `表名`.
- Improved GLM layout table title propagation and raw table-title fallback handling.
- Generate local table semantic descriptions from reliable table names and column headers without calling VLM.
- Documented the rule that code and documentation edits require explicit user modification instructions.

### Fixed

- Fixed PDF2MD Enhanced table results where VLM/GLM table names could be returned only in raw metadata or semantic fields and fail to populate `items[].title`.
- Aligned the single-page table README/spec with the actual current response shape.

## v1.2.0 - 2026-05-19

### Added

- Added PDF2MD Enhanced single-page extraction tools for tables, formulas, figures, structured output, layout analysis, and enhanced layout extraction.
- Added `revise_page_markdown` for image-based single-page Markdown revision in DocIntel review workflows.
- Added MCP Router schema-driven VLM/OCR config injection for external MCP tools, including `vlm_config`, `vlm_defaults`, and `ocr_config`.
- Added tests and script coverage for PDF2MD Enhanced single-page extraction and page Markdown revision flows.

### Changed

- Improved PDF2MD Enhanced hybrid OCR routing and documented provider configuration.
- Improved single-page table normalization, merged-cell handling, blank/unreadable cell status, and structured row output.
- Improved figure extraction output to include both figure names and semantic descriptions, with Chinese-language prompt guidance for Chinese documents.
- Kept PDF2MD GLM-OCR provider settings visible in MCP server metadata.
- Extended Plan2 smart import proxy timeouts and aligned MCP build platform handling.

### Fixed

- Fixed LLM provider list loading.
- Hardened MCP Router audit system token handling.
- Configured MCP message size limits.
- Fixed Aliyun MCP routing and Plan2 API fallbacks.
- Improved deployment service selection and China mirror support.

## v1.0.2 - 2026-04-17

- Previous tagged release.
