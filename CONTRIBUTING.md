# Contributing / Как помочь

An inbox handoff, a local review or an MCP tool call can usually reproduce a problem. Open an issue with the smallest
synthetic example, expected result and actual result. Include the OS,
Python version and release tag. For sensitive reports see [Security](SECURITY.md).

Test person-level handoffs and expiry with a temporary registry. Use fake commands for subprocess tests.

Run these checks in a fresh checkout after [setup](README.md). If you change
user-facing behavior, include the regression test and both README updates in
the same pull request. Keep the change focused. Contributions use [MIT](LICENSE).

```sh
python -m pytest
agent-flood-demo
```

## По-русски

Передача задачи, локальное ревью или вызов инструмента MCP помогут повторить ошибку. Укажите версию проекта, систему, версию
Python, что ожидали и что получили. Примеры нужны вымышленные.
О проблемах безопасности читайте в [SECURITY.md](SECURITY.md).

Проверяйте передачу и истечение задач на временном реестре. Для внешних команд используйте имитацию.

[Установите проект](README.ru.md) в чистом каталоге и запустите проверки выше.
Если меняете поведение, добавьте тест и поправьте оба README в том же PR.
Присылайте изменения на условиях [MIT](LICENSE).
