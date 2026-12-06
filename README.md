# dsh-go-ohos-attachment-fix

**不是 DSH Go 的发行版。** 这里只放鸿蒙（OpenHarmony / HarmonyOS）侧附件相关的补丁，以及一个能把补丁打进官方 HAP 的构建脚本。

对应上游 issue：

- #2499 —— 鸿蒙本机引擎下所有附件都发不出去（落盘 fsync 边界走到 `/` 被 EACCES）
- （新 issue 链接待补）—— 1.7.0 上图片附件仍然全部失败，根因在原生 image codec

## 补丁

两个补丁都放在 `runtime/patches-ohos-attachment/`，**不在** `runtime/patches/` 里。

后者是上游带 pins 登记的严格集合（见其 `TARGETS.md`）：目标集合的并集必须等于目录里全部 `.diff`，放一个未登记的文件进去会让 `patch-dsh` 在改写前直接失败。要正式并入，需要维护者用 `--record --target ohos` 在干净 npm 前缀上重算 pins——那是上游那侧的动作。

### `runtime/patches-ohos-attachment/ohos-attachment-boundary.diff`

`dsh-attachment-local` 的 `ensureDurableHome` 在 OHOS embedded 下把持久化上界取成文件系统根 `/`，于是同步过程一路打开 `/data/storage/el2`、`/data` 这些沙箱外的祖先目录并被 EACCES 打断——附件在 mkdir 之前就失败。

补丁在 `process.platform === "openharmony"` 且 `$DSH_HOME === join($HOME, ".dsh")` 时，把上界收窄到 `$HOME`。私有目录内的目录项照旧同步，沙箱内真正的写入错误仍会上报。

> 这个补丁的思路来自 [@tianxingleo](https://github.com/tianxingleo) 的 [`dsh-go-for-harmonyos`](https://github.com/tianxingleo/dsh-go-for-harmonyos)（issue #2499 的方案 B），我们只是验证它在 1.7.0 上仍可零改动套用。

### `runtime/patches-ohos-attachment/ohos-image-codec-fallback.diff`

1.7.0 打包的 `libdsh_image_codec.so` 在同一类真机上**能加载、identity 校验通过**，但 `inspect()` 对合法 JPEG/PNG 一律在 `container-scan` 阶段失败（`nativeStatus=0`，"OH image codec operation did not complete"），EXIF 方向归一化之后依然如此。结果是所有图片附件在 detect / normalize 阶段就被拒，根本走不到存储。

补丁给四个入口加降级路径：

| 入口 | 原生成功时 | 原生失败时 |
|---|---|---|
| `probeImage` | 原生 `probe` | JS 解析 PNG/JPEG/GIF/WebP 头拿 mediaType / 宽高 / alpha |
| `detectImage` | 原生 `detect` | 同上，并按 `limits` 校验像素数与边长 |
| `normalizeImage` | 原生 `encode` | 原字节直通，不做重编码 |
| `createRequestImage` | 原生 `encode` | 原字节直通，并把 pass-through 的 image 记入 `ohosEncodedImages`，满足 `verifyRequestImage` 的弱集合检查 |

**代价**：图片不再重编码/降采样，发给模型的是原图（几十 KB ~ 三百多 KB，比原生路径更费 token）；依赖归一化或原生编码的预览类功能可能仍然退化。文档类附件不受影响。

## 构建

```sh
python3 tooling/ohos/build-attachfix-hap.py \
    --source-hap dsh-go-1.7.0-ohos-unsigned.hap \
    --out dsh-go-1.7.0-ohos-attachfix.hap
