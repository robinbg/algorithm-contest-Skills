# 执行与证据说明

需要组织实际编译、对拍或批量运行时阅读。优先使用项目已经验证的工具；此处不要求固定语言、框架、比赛平台或外部模型。

## 编译、运行与隔离

编译选项与目标 OJ/题目语言一致。例如 C++17 题可在独立工作目录使用：

```text
g++ -std=gnu++17 -O2 -Wall -Wextra -Wshadow solution.cpp -o solution
```

这只是示例，不覆盖 C++14、Python、Java 等用户指定环境。审查中间整数宽度、容器边界、栈与内存；必要时另做 sanitizer 运行并明确这不是正式性能测量。

在已授权环境运行待测程序，设置时间、输出和需要的资源边界。对不可信代码使用现有隔离执行环境，不把普通子进程、进程组或本技能的脚本称为安全沙箱。离线验证不自动授权访问凭证、调用收费模型或提交/重判在线题目。

## 可选的轻量记录器

`scripts/run_cases.py` 只运行清单中的现有程序并记录结果，不负责出题、自动编译、安装依赖或选择标准答案。需要 Python 3 和标准库；在新目录保存本次结果：

```text
python scripts/run_cases.py --manifest audit/manifest.json --out audit/run-001
```

清单中的相对路径以清单所在目录为基准。程序命令使用参数数组，程序自带参数也放入数组；不通过 shell 解释，不将题目文本拼进命令。

```json
{
  "version": 1,
  "validator": {"command": ["python", "validator.py"], "reject_exit_codes": [1]},
  "oracle": {"command": ["python", "brute.py"]},
  "comparison": "tokens",
  "unique_output": true,
  "timeout_seconds": 2,
  "max_output_bytes": 1048576,
  "cases": [
    {"id": "tiny-01", "input": "inputs/01.in", "family": "targeted-edge", "seed": 17},
    {"id": "bad-range", "input": "inputs/invalid.in", "expected_validation": "invalid"}
  ],
  "candidates": [{"id": "candidate-a", "command": ["python", "candidate.py"]}]
}
```

字段与语义：

- `validator` 可省略；缺失时输入合法性为 unchecked，不声称已有机器合法性证明。`reject_exit_codes` 声明已核实的普通拒绝码，取值为去重的 `1..255`，默认空数组。`0` 只表示该 validator 接收；声明码表示拒绝，其他非零、信号或崩溃码表示 validator-error。testlib 等程序应依其实际协议配置，不能照抄示例 `[1]`。若普通异常和拒绝使用同一码，仅靠退出码无法区分，须审查源码或在适配器中区分预期拒绝与执行故障。
- `expected_validation` 为 `valid`（默认）或 `invalid`。非法探针用于查 validator，不进入候选错解比较。
- `oracle` 可省略；也可逐例用 `expected` 指向已有、来源已审查的答案文件。两者都缺失时仅检查输入，不编造 `.ans` 或候选结果。
- 存在实际答案比较链时，`comparison` 显式设为 `exact`、`tokens` 或 `checker`。前两者还需 `unique_output: true`，仅适用于已确认的唯一输出协议；这是使用者的协议声明，不是脚本证明。多解、容差等使用语义 checker。仅检查输入、无答案来源或无候选比较时可省略，报告记为 `not-used`，不需要伪造唯一输出声明或 dummy checker。
- 使用 `checker` 时提供 `checker.command`。脚本在该命令后追加 `输入路径 实际输出路径 期望输出路径`。退出码 `0` 表示接受、`1/2` 表示拒绝，其他状态表示 checker 故障；这不是所有平台的通用协议，实际程序不兼容时用明确的适配器并保存版本。
- `family`、`seed` 是记录信息，不自动证明覆盖质量或最大规模。生成器命令、源码等可另随报告保存。
- `timeout_seconds` 和 `max_output_bytes` 是本地运行边界，不能冒充 OJ 的正式时限或内存限制。

输出 `report.json`、每个程序的 stdout/stderr 和运行身份信息。输入拒绝、oracle 异常、超时、输出超限、checker 异常均保留，不为得到漂亮汇总而静默删例。旧输出目录会被拒绝，避免覆盖此前证据。

CLI 退出 `0` 只表示本次记录流程完成，不表示所有检查通过；`2` 表示清单/参数/输出目录问题，`3` 表示记录器内部失败。读取报告中的验证、比较和执行状态后再判断，不能把 `complete` 或退出 `0` 写成“通过验题”。

运行结果使用“与答案来源相符/不符、未检查、timeout、checker-error”等事实状态。它没有验证 oracle 证明、validator 完备性或 checker 语义；这些仍需主流程独立审查。命令引用脚本的第三方依赖、动态加载文件或解释器环境，不会仅因记录了命令而自动获得完整版本锁定，必要时另记录依赖版本与哈希。

## 最终核验

对本次交付的所有输入重新跑选定的合法性与答案链路，记录输入、答案、程序与比较器版本。若没有可用 validator，只能逐项核查约束并写明缺少机器检查；若没有可靠答案，只交付未回答输入与覆盖说明。

修复任一组件后重新跑受影响的失败见证和相关覆盖。不要复用旧二进制、旧答案或与当前源码不符的日志来证明新版本通过。

## 方法来源

在保留 [algorithm-contest-tester 原版](https://github.com/robinbg/algorithm-contest-Skills/tree/main/algorithm-contest-tester) 攻击审查定位的基础上，独立整理了以下流程思想：

- [validate-solution / Competitive-Programming-Problem-Generation](https://github.com/Anhdung1478/Competitive-Programming-Problem-Generation)：将规格、编译、动态验证和跨材料一致性作为可检查环节；发现标程错误时不继续依赖它生产答案。
- [agentic-testgen](https://github.com/xieTwim/agentic-testgen)：结合定向小例、合法压力、多尺度生成和小域枚举，保存每例意图，区分有/无答案来源模式，并在交付前逐文件重验。

没有移植其固定平台目录、默认 checker、模型调用、自动改写标程或固定测试数量。已有错解可用于验证，但数据覆盖仍由题意独立导出；同源程序一致和 validator 自证不能替代独立正确性证据。
