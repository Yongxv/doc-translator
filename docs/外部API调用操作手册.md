# 外部 API 翻译模型调用操作手册

## 一、泄密风险分析

### 风险概述

**有泄密风险。** 当前项目处理的文档（OEM-A 技术组件需求规格书、OEM-B 性能规格书、OEM-C 设计规格书等）均属于企业机密文件。调用外部 API 时，文档原文内容会通过网络发送到第三方服务器，存在以下风险：

### 风险矩阵

| 风险类型 | 严重等级 | 说明 |
|---------|---------|------|
| **文档内容泄露** | 🔴 高 | 翻译时原文段落通过 HTTPS 发送到外部 API 服务器，对方可记录/存储请求内容 |
| **API Key 泄露** | 🟡 中 | Key 存储在 config.yaml 或前端输入框中，若代码仓库泄露则 Key 暴露 |
| **传输层截获** | 🟢 低 | 使用 HTTPS 加密传输，中间人攻击难度高，但不排除企业网络代理/审计设备截获 |
| **合规违约** | 🔴 高 | 客户文档通常签署 NDA（保密协议），未经客户许可使用外部 API 处理文档可能违反合同条款 |
| **数据驻留** | 🟡 中 | 阿里云 DashScope / OpenAI 可能在海外或国内不同区域处理数据，涉及数据跨境流动 |

### 两个外部 API 的具体风险

#### 1. OpenAI API (`api.openai.com`)
- 数据发送到 OpenAI 美国服务器
- OpenAI 的数据使用政策：默认 API 请求**不会**用于训练模型（2023年3月起），但会保留 30 天用于滥用审查
- **跨境数据传输**：受中国《数据安全法》《个人信息保护法》约束
- 适用于：公开文档、非保密内容、客户明确授权的场景

#### 2. 阿里云 DashScope Qwen-MT-Lite (`dashscope.aliyuncs.com`)
- 数据发送到阿里云国内服务器
- 受阿里云服务条款约束
- **不跨境**，但仍离开企业内网
- 适用于：国内合规要求较高但仍需外部处理的场景

### 缓解措施建议

| 措施 | 效果 | 实施方式 |
|------|------|---------|
| 脱敏后调用 | ⭐⭐⭐⭐ | 翻译前替换客户名称、项目代号、零件编号等敏感信息，翻译后还原 |
| 仅用公开文档测试 | ⭐⭐⭐⭐⭐ | 使用公开可下载的标准文档（如 ECE 法规、ISO 标准）做测试，不碰机密文档 |
| 获得客户书面授权 | ⭐⭐⭐⭐ | 在 NDA 中增加"允许使用第三方 API 进行翻译处理"条款 |
| 仅用于非保密项目 | ⭐⭐⭐ | 仅对无保密要求的内部文档使用外部 API |
| 本地模型为主 | ⭐⭐⭐⭐⭐ | 日常使用本地 Qwen 3.5-35B，外部 API 仅用于对比测试 |

### 推荐做法

> **日常生产**：使用本地模型（Qwen 3.5-35B），零泄密风险。
> **对比测试**：仅使用脱敏文档或公开文档调用外部 API。
> **客户授权后**：在客户明确书面授权的前提下，可对特定项目使用外部 API。

---

## 二、外部 API 调用操作手册

### 前置条件

- 项目已部署，Streamlit 服务可正常访问 `http://localhost:8502/`
- 拥有 OpenAI API Key 或 阿里云 DashScope API Key
- 网络可访问对应 API 端点

### 步骤 1：获取 API Key

#### 方式 A：阿里云 DashScope（推荐，国内访问快）

1. 访问 https://dashscope.console.aliyun.com/
2. 登录阿里云账号（需企业实名认证）
3. 左侧菜单 → "API-KEY 管理" → 创建新 API Key
4. 复制 Key（格式：`sk-xxxxxxxxxxxxxxxxxxxxxxxx`）
5. 免费额度：新用户赠送 100 万 tokens，足够测试

#### 方式 B：OpenAI API

1. 访问 https://platform.openai.com/api-keys
2. 登录 OpenAI 账号
3. "Create new secret key" → 复制 Key（格式：`sk-xxxxxxxx`）
4. 需绑定信用卡，按用量计费

### 步骤 2：配置 API Key

有两种方式，任选其一：

#### 方式 A：通过前端 UI 配置（推荐，无需改代码）

1. 打开 `http://localhost:8502/`
2. 左侧栏 → **设置** 区域
3. 模型模式选择 **🌐 外部 API**
4. 选择 API 模型：
   - **🔧 OpenAI 兼容**：填写 API Key、Base URL（默认 `https://api.openai.com/v1`）、模型名称（默认 `gpt-4o`）
   - **🌐 Qwen-MT-Lite**：仅填写 DashScope API Key，Endpoint 和模型名已预置
5. 页面会弹出 ⚠️ 警告提示，确认符合公司数据安全要求后继续

#### 方式 B：通过配置文件配置

编辑 [config.yaml](file:///c:/Users/当前用户/Desktop/doc-translator/config.yaml)：

```yaml
# 将模型模式改为 api
model_mode: "api"

api:
  llm:
    base_url: "https://api.openai.com/v1"
    model_name: "gpt-4o"
    api_key: "sk-你的API密钥"      # 填入 Key
    max_tokens: 4096
    temperature: 0.1

  qwen_mt_lite:
    base_url: "https://dashscope.aliyuncs.com/compatible-mode/v1"
    model_name: "qwen-mt-lite"
    api_key: "sk-你的DashScope密钥"  # 填入 Key
    max_tokens: 4096
    temperature: 0.1
    supports_system_role: false
```

修改后重启服务生效。

### 步骤 3：执行翻译测试

1. 在左侧栏 **文件上传** 区域，拖入测试文档
   - ⚠️ **务必使用脱敏文档或公开文档，不要使用客户机密文档**
2. 选择翻译方向（如：英语 → 中文）
3. 选择输出模式（纯译文 / 双语对照）
4. 点击 **开始翻译**
5. 等待翻译完成，在右侧下载结果

### 步骤 4：对比评估

1. 将外部 API 译文与本地模型译文（Qwen 3.5-35B）放对比目录
2. 使用评测模板打分：`python gen_eval_template.py 评测人姓名`
3. 回收后汇总：`python merge_eval_results.py 评测包/`

---

## 三、注意事项

### 网络要求

| API | 网络要求 |
|-----|---------|
| OpenAI (`api.openai.com`) | 需能访问海外网络，企业内网通常无法直接访问 |
| DashScope (`dashscope.aliyuncs.com`) | 国内公网即可访问，延迟低 |

### 费用参考

| 模型 | 输入价格 | 输出价格 | 100页文档估算 |
|------|---------|---------|-------------|
| GPT-4o | $2.5/百万tokens | $10/百万tokens | ~$3-8 |
| Qwen-MT-Lite | ¥0.5/百万tokens | ¥2/百万tokens | ¥1-3 |
| 本地 Qwen 3.5-35B | 免费 | 免费 | 仅消耗 GPU 算力 |

### 安全红线

1. **绝不**将含客户名称、项目代号、零件编号的原始机密文档直接发送到外部 API
2. **绝不**将 API Key 提交到 Git 仓库（config.yaml 中 api_key 应为空字符串，通过 UI 输入）
3. **绝不**在公共网络环境下调用 API（可能被中间人截获）
4. 测试完成后，建议将 `model_mode` 改回 `"local"`，避免误操作

### 故障排除

| 问题 | 原因 | 解决 |
|------|------|------|
| `LLM API 返回错误 (HTTP 401)` | API Key 无效或过期 | 重新获取 Key 并填入 |
| `LLM API 返回错误 (HTTP 429)` | 请求频率超限 | 降低并发数（config.yaml 中 `max_workers: 2`） |
| `LLM API 调用失败: timed out` | 网络不通或响应慢 | 检查网络，增大超时（config.yaml 中 `timeout: 180`） |
| OpenAI 连接失败 | 企业内网无法访问海外 | 换用 DashScope 或配置代理 |
| Qwen-MT 译文格式异常 | 不支持 system role | 已自动处理（`supports_system_role: false`），无需干预 |
