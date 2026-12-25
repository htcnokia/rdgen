# 基于私有品牌仓库的 GitHub Actions 构建（Windows 客户端）

本 fork 把上游 rdgen「网页表单 → rdgen 服务器生成加密 zip → 工作流解密」的链路，替换为
「私有品牌仓库 `htcnokia/rdgen-branding` → CI 只读检出 → 校验并导出参数 → 编译」。
所有品牌参数（服务器地址、中继地址、公钥、名称、主题色、`custom_.txt` 设置）与素材（logo、ico）
以及**编译产物（exe/msi）**都只存在于**私有仓库**；公开仓库 `htcnokia/rdgen` 只保存工作流与 Secrets
（只读部署私钥 + 仅用于发布 Release 的细粒度 PAT），不上传任何客户端 Artifact，也不创建公开 Release。

```
htcnokia/rdgen-branding (private)                htcnokia/rdgen (public)
├── branding.json   构建参数                      ├── .github/workflows/generator-windows.yml
├── assets/icon.png / icon.ico / logo.png         ├── .github/workflows/third-party-RustDeskTempTopMostWindow.yml
├── assets/privacy.png (可选)                     ├── .github/workflows/validate-branding.yml
├── keys/id_ed25519.pub  服务端公钥               ├── .github/actions/load-branding/action.yml
└── Releases/build-*    exe/msi/SHA256SUMS        └── .github/scripts/load_branding.py (+ 单元测试)
        ▲                        ▲
        │ 只读部署密钥            │ 细粒度 PAT (Contents: read/write，仅此仓库)
        │ (Deploy keys)          │
        └── Secret: BRANDING_REPO_DEPLOY_KEY ─────┴── Secret: BRANDING_RELEASE_TOKEN
```

## 1. 触发方式

| 工作流 | 触发 | 用途 | 耗时 |
| --- | --- | --- | --- |
| `generator-windows.yml`（Custom Windows Client Generator） | `workflow_dispatch` | 编译 Windows x64 客户端（exe + msi） | 冷缓存约 50 分钟；缓存命中约 25–35 分钟 |
| `validate-branding.yml`（Validate Branding） | `workflow_dispatch` | 预检：在 ubuntu 与 windows 运行器上验证部署密钥可读私有仓库、`branding.json`/素材/公钥合法、加载脚本单元测试通过 | 约 1 分钟 |

`generator-windows.yml` 的输入：

| 输入 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `version` | 是 | `1.5.5` | RustDesk 源码 tag（签出 `refs/tags/<version>`）；填 `master` 则构建默认分支 |
| `app_version` | 否 | 空 | 覆盖写入 `Cargo.toml` 的应用版本号（如 `1.5.5+build7`），空则用 tag 自身版本 |
| `branding_ref` | 是 | `main` | 品牌仓库的分支/tag/commit，用于可复现构建（可固定到某个 commit SHA） |
| `release_tag` | 否 | 空 | 在**私有品牌仓库**创建该 tag 的 Release 并上传产物；留空时自动生成 `build-<version>-<run_number>` |

`validate-branding.yml` 的输入：`branding_ref`（默认 `main`）。

## 2. 构建步骤（`generator-windows.yml`）

0. **`preflight`**（复用 `validate-branding.yml`，约 1 分钟）：在耗时 20+ 分钟的 Windows 构建开始前，先验证 `BRANDING_REPO_DEPLOY_KEY` 能检出品牌仓库、`branding.json` 能通过校验，以及 `BRANDING_RELEASE_TOKEN` 对 `htcnokia/rdgen-branding` 具备读写权限（`check_release_token.py` 创建一个 `draft: true` 的临时 Release `ci-token-probe-*` 随即删除，直接实测发布步骤所需的 Contents 写权限；草稿不会产生 tag 或公开可见内容）。任一项失败都会立即给出可操作报错，所有后续 job 均被跳过。
1. **`generate-bridge`**（复用 `bridge.yml`，ubuntu）：签出 RustDesk 源码，生成 flutter-rust-bridge 绑定并上传 `bridge-artifact`。
2. **`build-RustDeskTempTopMostWindow`**（复用 `third-party-RustDeskTempTopMostWindow.yml`，windows-2022）：
   检出品牌仓库 → `load-branding` → 编译 `WindowInjection.dll`（仅当品牌仓库提供 `assets/privacy.png` 时替换隐私屏背景）→ 上传 `topmostwindow-artifacts`。
3. **`build-for-windows-flutter`**（windows-2022，x64）：
   1. 签出 `rustdesk/rustdesk` 指定 tag（含 `libs/hbb_common` 子模块）；
   2. 稀疏签出本仓库的 `.github/actions/load-branding/` 与 `.github/scripts/` 到 `rdgen-ci/`；
   3. 用 Secret `BRANDING_REPO_DEPLOY_KEY`（部署私钥）把 `htcnokia/rdgen-branding` 检出到 `branding/`，`persist-credentials: false`；
   4. 运行 `./rdgen-ci/.github/actions/load-branding`：校验并导出 `appname`、`filename`、`server`、`serverPort`、`relayServer`、`apiServer`、`key`、`custom`、`urlLink`、`downloadLink`、`theme*`、各资源开关等变量到 `GITHUB_ENV`（变量名与上游 rdgen 完全一致，后续步骤未改动逻辑）；
   5. 应用补丁：自定义 app 名/公司名/URL、写入服务器地址/端口/公钥（`libs/hbb_common/src/config.rs`）、`allowCustom`/强制预设密码/移除 Setup Server 提示/主题色/打印机后台处理补丁、替换 Flutter 图标与 logo；
   6. 安装 LLVM/Flutter/unzip/ImageMagick/vcpkg 依赖，替换 RustDesk 定制 Flutter 引擎，编译 RustDesk，放置 `printer-adapter`；
   7. 组装自解压便携版 exe → 构建 MSI → 可选代码签名（配置了 `SIGN_BASE_URL`/`SIGN_API_KEY` 时）→ 重命名为 `<filename>.exe` / `<filename>.msi`。

> 与上游的差异：上游先检出 rdgen 再检出 RustDesk（两次都落在工作区根目录，后一次会清空前一次），
> 本工作流改为先检出 RustDesk，再把工具脚本放到 `rdgen-ci/`、品牌仓库放到 `branding/`，互不覆盖。

## 3. 产物输出

`build-for-windows-flutter` 最后三步：

- **Package outputs and checksums**：收集 `./dist/<filename>.exe`（自解压便携版）与 `./dist/<filename>.msi`，生成 `SHA256SUMS.txt` 并打印。
- **Require private release token**：若 Secret `BRANDING_RELEASE_TOKEN` 未配置，立即报错终止，避免编译完成后才失败。
- **Publish client to private branding repository Release**：用 `gh release create/upload`（`GH_TOKEN` 为该 PAT）把 `dist/*` 发布到 `htcnokia/rdgen-branding` 的 Release；tag 为 `release_tag`，留空时自动用 `build-<version>-<run_number>`；同名 tag 已存在则 `--clobber` 覆盖上传。

> 排错：若发布步骤报 `HTTP 403: Resource not accessible by personal access token (https://api.github.com/repos/htcnokia/rdgen-branding/releases)`，
> 说明 `BRANDING_RELEASE_TOKEN` 是一个有效但权限不足的细粒度 PAT（编译和品牌配置均正常）。请直接运行
> `Validate Branding` 工作流，其中 `validate-release-token` job 会给出精确分类：
> 401 = PAT 失效/过期；404 = 该 PAT 的 Repository access 未勾选 `htcnokia/rdgen-branding`；
> 写探针 403 = 该 PAT 只有只读权限，需要把 Repository permissions → Contents 改为 **Read and write**（classic PAT 则需要 `repo` scope）。

下载位置：`https://github.com/htcnokia/rdgen-branding/releases`（需登录有该私有仓库访问权限的账号；匿名访问返回 404）。
公开仓库 `htcnokia/rdgen` 不再上传客户端 Artifact，也不创建 Release；job 权限已降为 `contents: read`。
未配置签名服务时产物未签名，Windows SmartScreen 会提示未知发布者；`<filename>.exe` 内部包装的宿主 exe 名为 `<appname>.exe`。

> 说明：工作流内部用于 job 间传递的 `bridge-artifact` 与 `topmostwindow-artifacts` 仍存在于公开运行记录中，
> 但它们不含 exe/msi 安装包或品牌配置；若将来启用 `assets/privacy.png`，建议把这两个中间 Artifact 的
> `retention-days` 设为 1 天以缩短暴露窗口。

### 已验证的实跑结果

- 预检：Actions 运行 `Validate Branding (main)`（run 51539204422）ubuntu、windows 两个 job 全部成功，仓库为 public 时日志中未出现服务器地址与公钥明文。
- 构建：`Custom Windows Client Generator (1.5.5)`（run 51539479430，`branding_ref=main`，无签名 Secrets）**success**；
  产物包含 `nanolink.exe`（25,912,320 bytes，PE32+）、`nanolink.msi`（26,421,303 bytes，OLE/CFB）、`SHA256SUMS.txt`，两项 SHA256 与本地复算一致；
  exe 内嵌 `NanoLink` 字符串、MSI 内嵌 `NanoLink` / `NanoLink Technologies`；日志中服务器地址、公钥、`custom` 均以 `***` 呈现。
- 产物已归档到私有仓库 Release `htcnokia/rdgen-branding` 的 `build-1.5.5-1`（3 个资产）；匿名访问该 Release API 与资产下载链接均返回 404，认证访问返回 200。
- 首次运行因 vcpkg 与 Rust 缓存为空耗时约 51 分钟（vcpkg 约 14 分钟、Rust 编译约 19 分钟），缓存保存成功后再次运行会明显缩短。

## 4. 私有仓库访问配置

| 位置 | 配置项 | 值/说明 |
| --- | --- | --- |
| `htcnokia/rdgen-branding` → Settings → Deploy keys | 部署公钥 | 标题 `rdgen-ci-readonly (htcnokia/rdgen Actions)`，**不勾选 Write access**（只读）；已添加并验证 |
| `htcnokia/rdgen` → Settings → Secrets and variables → Actions | `BRANDING_REPO_DEPLOY_KEY` | 上述部署密钥的**私钥**（OpenSSH ed25519 私钥全文），仅工作流可读 |
| `htcnokia/rdgen` → Settings → Secrets and variables → Actions | `BRANDING_RELEASE_TOKEN` | **细粒度 PAT**（Settings → Developer settings → Personal access tokens → Fine-grained tokens）：仅选仓库 `htcnokia/rdgen-branding`，权限仅 `Contents: Read and write`，无过期或设置轮换提醒；用于 `gh release` 发布私有 Release |
| `htcnokia/rdgen` → Actions → General | Workflow permissions | 默认只读即可；`build-for-windows-flutter` 在 job 级声明 `contents: read` |

工作流侧写法（`actions/checkout@v7` 原生支持 `ssh-key`）：

```yaml
- name: Checkout private branding repository
  uses: actions/checkout@v7
  with:
    repository: htcnokia/rdgen-branding
    ref: ${{ inputs.branding_ref }}
    ssh-key: ${{ secrets.BRANDING_REPO_DEPLOY_KEY }}
    persist-credentials: false
    path: branding
```

安全性说明：

- 部署密钥只对 `rdgen-branding` 一个仓库有**只读**权限，权限远小于 PAT；不占用账号级 token，也不会随 fork 同步泄露。
- SSH 部署密钥不能调用 GitHub Releases REST API，因此发布产物单独使用 `BRANDING_RELEASE_TOKEN`（细粒度 PAT，仅 `rdgen-branding` 的 `Contents: read/write`）；该 PAT 不参与品牌仓库检出，且作用范围与该只读密钥分离。
- 检出后不保留凭据（`persist-credentials: false`），后续步骤的 `git` 操作不会携带该密钥。
- 公开仓库日志可见：`load-branding` 在输出任何内容之前对 `key`、`server`、`relayServer`、`apiServer`、`custom`、`updatePublicKey` 执行 `::add-mask::`，并且脚本本身从不打印这些值；Step Summary 只包含应用名、素材尺寸/哈希等非敏感信息。
- 所有进入 `sed`/shell 的字段（主机名、端口、公钥、URL、颜色、`compname`）都经过严格字符白名单校验；`custom` 只允许字符串值；校验失败直接中止任务。
- 品牌仓库改动不会自动触发 `htcnokia/rdgen` 的构建，需要在 Actions 中手动触发 `validate-branding` / `generator-windows`，避免私有内容通过构建日志被探测。

### 其他 Secrets（可选，沿用上游）

| Secret | 用途 |
| --- | --- |
| `SIGN_BASE_URL` / `SIGN_API_KEY` | 代码签名服务（`<SIGN_BASE_URL>/sign/`）。未配置时跳过签名，产物为未签名版本 |

上游 rdgen 服务器相关 Secrets（`GENURL`、`ZIP_PASSWORD`、`token` 等）在本工作流中**已不再使用**。

## 5. 品牌仓库字段与素材要求

详见 `htcnokia/rdgen-branding` 仓库的 `README.md`。要点：

- `branding.json`：`appname`（ASCII）、`filename`（ASCII）、`server`、`serverPort`（默认 21116）、`relayServer`（写入 `custom.txt` 的 `override-settings["relay-server"]`）、`apiServer`（默认 `<server>:21114`）、`urlLink`、`downloadLink`、`compname`、`updatePublicKey`、`flags`、`theme`、`custom`。
- `keys/id_ed25519.pub`：RustDesk 服务端公钥，单行 44 字符 base64（32 字节 ed25519），优先级高于 `branding.json.key`。
- `assets/icon.png`：正方形 PNG（128–4096 px，推荐 256/512）；`assets/icon.ico`：可选，提供时直接使用，缺省由 ImageMagick 从 `icon.png` 生成多尺寸 ico；`assets/logo.png`：客户端内 logo（64–4096 px）；`assets/privacy.png`：可选。

当前仓库中的值为**占位示例**（品牌 `NanoLink`、`*.example.com`、演示 ed25519 公钥），上线前替换为真实值即可，工作流无需再改。

## 6. 本地校验

```bash
python .github/scripts/test_load_branding.py          # 27 个用例：正向导出、缺字段/非法值/坏素材拒绝、GITHUB_ENV 输出与脱敏
BRANDING_DIR=/path/to/rdgen-branding python .github/scripts/load_branding.py   # 对真实品牌目录试跑
```

## 7. 其他平台工作流状态

`generator-linux.yml`、`generator-macos.yml`、`generator-android.yml`、`generator-windows-x86.yml`、`sh-generator-windows.yml`
保留上游「rdgen 服务器 + 加密 zip（`zip_url` 输入）」方式，未在本 fork 中改造；`fetch-encrypted-secrets.yml` 与
`.github/actions/decrypt-secrets` 仍被它们引用。若要迁移到品牌仓库，可在其各构建 job 中按第 2 节的方式替换
`setup`/`decrypt-secrets` 步骤，并复用 `load-branding`（变量名与上游一致），再把 `get_png` 远程取图改为读取
`${{ env.branding_assets_dir }}`。

## 8. 防止误点 Sync fork 覆盖定制

本 fork 相对上游 `bryangerlach/rdgen` 有 7 个独有提交（9 个文件）。GitHub 的 **Sync fork → Update branch**
本身是合并（有冲突时会提示创建 PR 解决，不会静默丢弃提交），但一旦在冲突处理中选错上游版本，或使用
`gh repo sync --force` / `git reset --hard upstream/master`，就会丢失本 fork 的 CI 定制。

因此已对 `master` 启用分支保护（API 已验证生效）：

| 设置 | 值 | 作用 |
| --- | --- | --- |
| `lock_branch` | `true` | 分支只读、不可删除；**默认禁止从上游 fork 同步**（`allow_fork_syncing: false`），即 Sync fork 不可用 |
| `allow_force_pushes` | `false` | 禁止强制推送 |
| `allow_deletions` | `false` | 禁止删除分支 |
| `enforce_admins` | `false` | 仓库管理员可绕过保护推送自己的 CI 更新（无需频繁解锁） |

### 双分支模型：上游基线与定制层分离

| 分支 | 角色 | 保护 |
| --- | --- | --- |
| `master`（默认分支） | 承载本 fork 的品牌 CI 定制，Actions 均在此运行 | 锁定、禁止 fork syncing / 强推 / 删除；管理员可绕过推送 |
| `upstream-mirror` | 上游 `bryangerlach/rdgen:master` 的纯镜像，当前指向 `4178073` | 禁止强推 / 删除，允许快进更新 |

**不切换默认分支**的原因：GitHub 的 Sync fork 跟随「fork 默认分支 ↔ 上游默认分支」，若把默认分支改为
不同名分支，同步映射会变得不确定；保留 `master` 为默认分支并锁定，既彻底禁用 Sync fork，又让现有
Actions 触发、PR 目标与文档保持不变。

### 吸收上游 bug 修复与新功能

上游 66 个文件中本 fork 只改动 9 个（5 个纯新增，4 个修改：`generator-windows.yml` 228 行、
`third-party-RustDeskTempTopMostWindow.yml` 38 行、`docker-build.yml` 3 行、`README.md` 10 行），
其余 62 个文件可直接吸收。

**第 1 步：快进上游镜像（零冲突）**

```bash
git remote add upstream https://github.com/bryangerlach/rdgen.git   # 首次执行一次
git fetch upstream
git fetch origin
git checkout upstream-mirror
git merge --ff-only upstream/master
git push origin upstream-mirror
```

**第 2 步：把上游更新合入定制分支（有 diff 可审查、可回退）**

```bash
git log --oneline master..upstream-mirror        # 先看上游有哪些修复/新功能
git checkout -b sync-upstream-$(date +%Y%m%d)   # 从当前 master 拉出同步分支
git merge upstream-mirror                        # 或 cherry-pick 需要的提交
# 解决冲突（原则见下）
git push origin sync-upstream-$(date +%Y%m%d)
# 在 GitHub 上开 PR 到 master，审查 diff 后合并（管理员可绕过锁定合并）
```

冲突处理原则：

1. **上游改了 62 个未改动文件**（RustDesk 补丁、Linux/macOS/Android 工作流、rdgenerator 代码等）：
   正常合入即可，与定制互不干扰。
2. **上游改了 `README.md` / `docker-build.yml`**：通常手工合并上游新增段落，保留本 fork 的指引行与
   `PUBLISH_DOCKER` 跳过条件。
3. **上游改了 `generator-windows.yml` 的编译逻辑**（如 RustDesk 版本升级、补丁修复）：**不要简单选
   “保留我方版本”**，否则会丢掉上游的 bug 修复。应以合并后的上游文件为基线，把本 fork 的差异重新套上：
   先签出 RustDesk 源码 → 稀疏签出 `rdgen-ci/` 与品牌仓库 → `load-branding` → 本地图标/logo →
   私有 Release 发布（详见 `git diff upstream-mirror master -- .github/workflows/generator-windows.yml`）。

合入后验证顺序：`Validate Branding`（约 1 分钟）→ `Custom Windows Client Generator` 完整构建 →
确认产物仍发布到 `htcnokia/rdgen-branding` 的 Release、日志无敏感值泄露。

兜底恢复：本 fork 的 9 个定制文件已快照到私有品牌仓库 `htcnokia/rdgen-branding/ci-backup/rdgen/`，
恢复命令见 `ci-backup/README.md`。从备份恢复时只需新建分支、覆盖文件、提 PR 合并回 `master`，
Secrets（`BRANDING_REPO_DEPLOY_KEY`、`BRANDING_RELEASE_TOKEN`）与 deploy key 均不受影响。
