# pairwise-file-association-open

## 领域

应用开发

## 主题

文件关联与多实例打开

## 说明

六个故障修复 + 可重放事件管线，全部纯标准库实现，副作用经依赖注入
（虚拟文件系统、实例通道、存储字典、时钟、id 生成器），默认不触碰
真实系统注册表与网络。

| 故障 | 修复 | 入口 |
| --- | --- | --- |
| 按系统默认编码读，双击文本乱码 | 编码按探测识别 | `fas_encoding_detect` |
| 改了打开方式，下次双击回到原应用 | 关联按注册生效（写后回读校验） | `fas_register_assoc` |
| 双击多文件开多实例，保存互相覆盖 | 打开按单实例转发（多路径单消息） | `fas_single_instance` |
| 文件被占用直接报错退出 | 占用按只读打开 | `fas_busy_readonly` |
| 网络盘白屏数秒 | 加载按骨架先行（限时加载、超时留骨架） | `fas_skeleton_first` |
| 无效/网络路径无校验 | 路径按可用性校验（有界超时探测） | `fas_path_check` |

### 编码探测要点

BOM → UTF-16 空字节特征 → 严格 UTF-8 → 东亚分层识别 →
windows-1252/latin-1 兜底。东亚编码（gb18030/big5/shift_jis/euc-kr）
字节接受域大面积重叠，分层规则：

1. 全角假名占主导（≥30%）判 Shift-JIS——GBK 误入只可能落进半角假名区；
2. 谚文音节占主导（≥50%）判 EUC-KR；
3. 中文系 gb18030/big5 按脚本纯度（混入假名/谚文判负）与常用字比例评分。

### 单实例通道

- `MemoryInstanceChannel`：进程内锁 + 邮箱，测试与同进程协商用；
- `FileInstanceChannel`：基于 `flock` 锁文件 + JSONL 邮箱的真实
  单实例（Linux/macOS），后来者抢锁失败后把路径投递进队列即退出。

## 目录

- `desktop/__init__.py`
- `desktop/fileassoc.py`：6 个修复入口 + 9 个管线入口 + 可注入基础设施
- `tests/test_fileassoc.py`：15 个参数化契约用例
- `tests/test_behavior.py`：按真实故障场景编写的行为用例（编码对账、
  并发抢锁、占用降级、骨架超时、路径校验、事件重放等）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```
