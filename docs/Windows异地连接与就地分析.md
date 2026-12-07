# Windows异地连接与就地分析

更新：2026年12月7日，北京时间。本文是接入步骤；本次开发没有安装远程服务、建立远程连接或读取Windows上的数据。

## 目标与连接方式

Mac和Windows不需要在同一网络。两台电脑加入同一个Tailscale私有网络，再用Windows自带的OpenSSH Server连接。Tailscale负责网络连通，登录认证由Windows OpenSSH负责；不要把“启用Tailscale SSH”当作Windows SSH服务的安装步骤。

采集、纸上交易、实盘以及日志分析都在Windows运行。Mac发送分析参数，读取摘要、图表与必要的异常明细，不复制整份行情库，也不把正在写入的SQLite数据库通过共享盘挂载到Mac。

## 第一步：连接两台电脑

1. 在Windows和Mac分别安装Tailscale，并登录同一个个人网络；如果使用组织网络，确认访问规则允许Mac连接Windows的TCP 22端口。
2. 在设备列表确认两台设备在线，记下Windows的Tailscale地址，例如`100.x.y.z`。
3. Windows保持开机、联网，采集期间关闭自动休眠。Tailscale显示在线不等于SSH服务已启动。

官方安装入口：

- Windows：`https://tailscale.com/docs/install/windows`
- macOS：`https://tailscale.com/docs/install/mac`

## 第二步：Windows开启OpenSSH Server

在Windows的“可选功能”中安装**OpenSSH服务器**；只有“OpenSSH客户端”不够。也可以在管理员PowerShell中先查询：

```powershell
Get-WindowsCapability -Online | Where-Object Name -like 'OpenSSH.Server*'
```

仅在未安装时执行安装命令，然后启动服务：

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Start-Service sshd
Set-Service -Name sshd -StartupType Automatic
Get-Service sshd
Get-NetFirewallRule -Name OpenSSH-Server-In-TCP
```

最后两项应显示服务运行、入站规则存在且启用。若安装要求重启，先完成重启再检查。Windows防火墙与Tailscale网络规则都需要允许这次连接；建议把访问来源限定为Mac的Tailscale地址。此方案不要求路由器映射公网端口，也不要求将应用网页绑定到公网。

## 第三步：配置登录身份

建议使用专用的Windows普通账户分析数据。授予它研究数据与实盘日志的读取权限，以及单独分析输出目录的写入权限；不要为分析账户配置交易凭据。

长期使用推荐SSH公钥登录：Mac保留私钥，Windows只放公钥。普通账户的公钥文件是`C:\Users\用户名\.ssh\authorized_keys`。管理员账户的默认位置与权限不同，需按微软官方说明配置，不能机械套用普通账户路径。

实际接入时再生成或选择一把专用SSH密钥，并核对Windows主机指纹；不覆盖现有密钥文件，不把SSH私钥或交易私钥发送到聊天里。

## 第四步：测试连接

先用Mac终端连接，将下面的占位符换成实际用户名和Windows的Tailscale地址：

```sh
ssh Windows用户名@Windows的Tailscale地址
```

如已配置专用密钥，再增加`-i 密钥文件路径`。首次连接核对Windows主机指纹。连接成功后，才具备远程执行就地分析的条件；知道Tailscale地址本身不代表已获得登录权限。

如果Tailscale可连而SSH不通，检查Windows的`sshd`服务、两端访问规则和账户权限。能打开远程桌面也不代表SSH已经配置成功。

## 第五步：从Mac查看纸上及实盘对照页面

纸上服务继续监听Windows本机的`127.0.0.1`。用SSH把它转发到Mac：

```sh
ssh -N -L 127.0.0.1:18765:127.0.0.1:8765 Windows用户名@Windows的Tailscale地址
```

命令里的最后一个`8765`必须换成Windows启动器显示的**实际纸上网页端口**；端口占用时程序可能自动换端口。`18765`是Mac本地端口，可以换成空闲值。

保持这个SSH终端运行，在Mac浏览器打开`http://127.0.0.1:18765/`，进入“实盘对照”。页面填写的是**Windows本机**的V2数据目录，例如`D:\ArbLiveV2\data\v2`，不是Mac路径、Tailscale地址或网络共享路径。目录中应有`live-v2.sqlite3`。

关闭SSH隧道只断开Mac查看页面的连接，不会停止Windows上的采集或交易服务。要停止项目，仍使用Windows应用自己的停止入口。

## 就地分析时需要的信息

|信息|用途|
|---|---|
|Windows的Tailscale地址或设备名|找到远程主机|
|专用Windows用户名与已配置的SSH认证|建立受控连接|
|Windows程序与Python解释器路径|在Windows执行分析|
|纸上数据、V2日志与报告输出目录|读取原始数据、另存分析结果|
|实际网页端口|建立网页查看隧道|

采集原始数据和金融账本只读；报告单独保存。分析应限制并发、低优先级运行，记录分析截止时间及输入覆盖情况，必要时停止分析任务，不以修改原始交易结果来“修正”报告。

官方依据：微软OpenSSH安装与首次使用、Windows公钥管理，以及Tailscale的Windows/macOS安装文档。核对日期为2026年12月7日。

- `https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse`
- `https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_keymanagement`
