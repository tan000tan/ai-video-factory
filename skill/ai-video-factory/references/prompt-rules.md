# Wan2.1 1.3B 电影级分镜与 Prompt 黄金法则

本指南专为驱动 Wan2.1 T2V 1.3B 扩散模型制定。

---

## 🎯 核心四大黄金法则

### 1. 全片主角外观强制锚定（Subject Consistency）
Wan2.1 1.3B 没有内置 IP-Adapter 或 FaceID。为了防止跨镜头出现“换人”或“衣服变色”现象，**全片所有镜头的正向提示词开头必须使用完全相同的核心主角描述短语**。

### 2. 动作复杂度硬性护栏（Action Arc Limits）
- **单镜头最多 2 个简单可见动作**：以 `, then ` 或单个分句连接。
- **严禁使用 `' and '` 拼接复合动作**：如 `walks and runs and looks around` 易导致肢体畸变。
- **禁止抽象心理描写**：必须具象化为可见姿态与表情。

### 3. 光线与景别词汇敏感性
- 推荐：`golden hour warm sunset light`, `soft moonlight and deep shadows`, `diffuse overcast misty morning light`。
- 慎用：`sunlight filtering through dense tree canopy`（易造成全屏过曝或斑驳杂点）。

### 4. 旁白时长与帧数对齐控制
- **中文旁白字数控制**：每镜中文旁白建议控制在 **22 个汉字以内**（对应约 `<= 81 帧` / ~5 秒，避开纹理退化风险）。
- **V0.1 引擎硬门禁**：单镜旁白折算后所需帧数**硬上限为 `129` 帧（约 8.06 秒，需满足 `4n+1`）**，单项目上限 **`20` 镜**。超过 `129f` 会被 `video_factory.py` 直接拒绝，请拆分为多短镜。

---

## 📋 标准 Prompt 结构模板

```text
[主体描述锚点], [当前动作阶段], [环境与场景], [景别与运镜], [光线与色调], cinematic, realistic, detailed, 16:9
```

### 通用标准 Negative Prompt（SSOT）
```text
blurry, low quality, distorted, extra limbs, flickering, watermark, text
```
