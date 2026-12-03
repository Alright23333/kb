"""MCP 服务层的静态契约测试（不需要 fastmcp——它在容器里，本地没有）。

只检查一件真实的事：**错误路径必须抛 ToolError**，不能只是返回一段
"Error: ..." 的字符串。区别对客户端是实质性的：

    return "Error: Page 'x' not found"   → 协议层 isError=false
                                           客户端以为调用成功，把错误文本
                                           当正常结果塞进上下文
    raise ToolError("Page 'x' not found") → 协议层 isError=true
                                           客户端知道这是失败，可以重试/报错

后者才是 MCP 的语义。这一条在实机验证过（`call_tool_mcp` 的 `isError`
分别为 True / False），这里用静态断言把它钉住，防止以后又写回字符串返回。
"""

import io
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MCP = os.path.join(HERE, '..', 'mcp_server.py')


def _src():
    with io.open(MCP, encoding='utf-8') as f:
        return f.read()


class TestMcpErrorsAreRealErrors(unittest.TestCase):
    def test_toolerror_is_imported(self):
        self.assertIn('from fastmcp.exceptions import ToolError', _src())

    def test_no_string_returns_that_look_like_errors(self):
        """不允许 `return "Error: ..."` —— 那不会被协议层标成失败。"""
        bad = re.findall(r'return (f?"Error: .*")', _src())
        self.assertEqual(bad, [], '这些错误还是当字符串返回的：%r' % bad)

    def test_error_paths_raise(self):
        """每一条错误路径都得是 raise ToolError。"""
        src = _src()
        n = len(re.findall(r'raise ToolError\(', src))
        self.assertGreaterEqual(n, 18,
                                'raise ToolError 只有 %d 处，明显漏了错误路径' % n)

    def test_not_found_also_raises(self):
        """`Page 'x' not found` 这种不带 "Error:" 前缀的也要抛。"""
        bad = re.findall(r'return (f?"[A-Za-z]+ \'[^\']*\' not found")', _src())
        self.assertEqual(bad, [], '还有 not-found 是字符串返回的：%r' % bad)


if __name__ == '__main__':
    unittest.main()
