# Microsoft 正版登录申请指南（给“溟辙专用启动器”用）

启动器的登录代码和账号保存已经写好，但 Microsoft OAuth 需要一个属于这个启动器的 **Application (client) ID**，并且 Minecraft 侧目前还会检查这个 Client ID 是否已通过 **AppID 审核 / 白名单**。下面的操作只能由你自己完成；启动器不会、也不能替你注册微软应用或提交审核。

参考：

- [Minecraft AppID 注册/支持说明](https://help.minecraft.net/hc/en-us/articles/16254801392141)
- [AppID 审核表](https://aka.ms/mce-reviewappid)
- 第三方启动器遭遇 403 的社区反馈：[Microsoft Q&A](https://learn.microsoft.com/en-us/answers/questions/5984225/minecraft-services-http-403-invalid-app-registrati)
- 审核等待案例：[Microsoft Q&A](https://learn.microsoft.com/en-sg/answers/questions/6078582/minecraft-api-access-review-no-answer-yet-for-our)

## 1. 注册 Microsoft Entra 应用

1. 用你的 Microsoft 账号登录 [Microsoft Entra 管理中心](https://entra.microsoft.com/)（或 [Azure 门户](https://portal.azure.com/)）。
2. 搜索并进入 **Microsoft Entra ID → 应用注册（App registrations）→ 新注册**。
3. 名称填：`溟辙专用启动器`。
   - 应用名不要包含 Minecraft、Mojang、Microsoft、Xbox、Discord、Hypixel 等词。
4. **支持的账户类型**：建议选择“仅个人 Microsoft 账户”。Minecraft 账号是微软个人账号；启动器的登录代码使用 `consumers` 端点，这个选项最匹配。
5. **重定向 URI**：设备代码流程不需要，留空即可。
6. 点击“注册”。
7. 在应用“概述”页面复制 **应用程序(客户端) ID（Application (client) ID）**。这就是启动器需要的 Client ID。
   - 它不是密码，也不是客户端密钥；可以填进启动器配置。
   - 不要创建或泄露客户端密钥（client secret）；本启动器按桌面公共客户端处理，不需要它。
8. 进入该应用的 **身份验证（Authentication）**，把 **允许公共客户端流（Allow public client flows）** 设为“是”，保存。
9. API 权限保持默认的 Microsoft Graph `User.Read` 即可；启动器会在登录时请求 `XboxLive.signin offline_access` 权限并让用户在浏览器里授权。
   - 不需要添加客户端密钥或证书。

> 个人 Microsoft 账号在创建 Entra 租户时可能遇到验证、地区或绑卡提示，这不是启动器能控制的部分；如果遇到，按门户提示处理或改用已有的可用 Entra 租户。

## 2. 提交 Minecraft AppID 审核

到 Minecraft 的 AppID 注册/审核入口提交你的 Client ID 和启动器用途说明：

- 支持页：<https://help.minecraft.net/hc/en-us/articles/16254801392141>
- 审核表：<https://aka.ms/mce-reviewappid>

建议准备：

- 应用名称：溟辙专用启动器
- 应用 Client ID：从第 1 步复制
- 用途：个人自用的 Minecraft Java 版启动器 / 个人启动器
- 说明：仅用于用户本人合法拥有的 Microsoft 账号登录，不绕过正版验证，不提供离线登录
- 联系人邮箱

提交后等待结果。尚无批准时，登录流程会在 Minecraft 登录接口返回：

`HTTP 403 Invalid app registration`

这是审核状态问题，不是账号密码或网络问题。审核通过时间无法保证。

## 3. 在启动器中使用 Client ID

审核通过后，把 Client ID 写入 `F:\MingZheLauncher\data\config.json` 的 `client_id` 字段。正式桌面版从配置读取这个 Client ID，不提供在界面中输入或更换其他 Client ID 的入口。

然后打开桌面上的 **溟辙专用启动器**，进入“账号”页面，点击“使用 Microsoft 账号登录”：

1. 启动器显示一个设备验证码，并自动打开浏览器；
2. 你在浏览器里输入验证码，并用 Microsoft 账号授权；
3. 启动器依次完成 Xbox Live / XSTS / Minecraft 登录；
4. 读取你的 Minecraft 档案（玩家名、UUID），并验证你拥有 Minecraft: Java Edition；
5. 把刷新令牌用 Windows DPAPI 加密保存到 `F:\MingZheLauncher\data\accounts.json`。

正式桌面版不提供离线、游客或绕过认证的登录入口。开发或命令行测试仍可使用 `login` 命令，但正式界面只使用配置里内置的 Client ID。

## 常见错误

| 错误 | 含义 |
|---|---|
| `403 Invalid app registration` | Client ID 尚未通过 Minecraft AppID 审核/白名单，或审核未覆盖这个应用 |
| `invalid_client` / `unauthorized_client` | Client ID 不正确，或应用没有开启“允许公共客户端流” |
| 获取档案返回 404 | 该 Microsoft 账号没有购买 Minecraft Java 版，或还没有 Minecraft 档案 |
| `XErr=2148916233` | 账号还没有 Xbox 档案，先去 xbox.com 创建档案 |
| `XErr=2148916238` | 未成年人账号，需要加入 Microsoft 家庭组并由监护人批准 |
| 登录超时 | 设备代码过期，重新运行 `login` |

登录成功后，账号会出现在：

```powershell
& $py -m mclauncher.cli accounts list
```

启动已安装版本：

```powershell
& $py -m mclauncher.cli launch 1.21.8
```

启动器没有离线登录入口；没有成功登录时 `launch` 会拒绝启动。
