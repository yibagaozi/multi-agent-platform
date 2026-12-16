"""Recognize only short, explicit continuation commands, never arbitrary new requirements."""
import re


def is_continue(text):
    normalized = re.sub(r'[\s.!！。?？]+', ' ', str(text).casefold()).strip()
    return normalized in {'continue', 'continue your work', 'please continue', 'keep going',
                          '继续', '请继续', '继续执行', '继续完成', '继续你的工作', '接着做', '继续原任务'}
