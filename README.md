# pairwise-file-association-open

## 领域

应用开发

## 主题

文件关联与多实例打开

## 说明

编码按探测识别、关联按注册生效、打开按单实例转发。

## 目录

- `desktop/__init__.py`
- `desktop/fileassoc.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_fileassoc.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
