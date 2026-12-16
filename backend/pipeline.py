"""
翻译流水线 — 编排各模块完成端到端翻译

流程:
  1. 加载配置 & 词汇库
  2. 根据文件类型选择翻译器
  3. 执行翻译
  4. 返回结果和输出路径
"""
import logging
from pathlib import Path
from typing import Optional, Callable, Dict
import threading

from backend.config import AppConfig, load_config
from backend.model.llm import create_llm
from backend.glossary.loader import GlossaryManager
from backend.translator.base import TranslationEngine, ProgressCallback, WatermarkOptions
from backend.translator.docx_translator import DocxTranslator
from backend.translator.pptx_translator import PptxTranslator
from backend.translator.xlsx_translator import XlsxTranslator
from backend.translator.pdf_translator import PdfTranslator
import os

logger = logging.getLogger(__name__)

# 文件扩展名 → 翻译器映射
TRANSLATOR_MAP = {
    ".docx": DocxTranslator,
    ".pptx": PptxTranslator,
    ".xlsx": XlsxTranslator,
    ".pdf": PdfTranslator,
}

# 词汇库进程级缓存：以 (主词汇库路径, 德语手册路径) 为键。
# 加载 1.5w 条术语 + 德语手册约需 2s；前端每次交互都会新建
# TranslationPipeline，若无缓存则每次 rerun 都重新解析 Excel 导致页面卡顿。
_GLOSSARY_CACHE: Dict[tuple, GlossaryManager] = {}
_GLOSSARY_LOCK = threading.Lock()


def _load_glossary(glossary_file: str, german_file: str,
                   user_glossary=None) -> GlossaryManager:
    """按路径加载词汇库（进程级缓存，双检锁保证并发下只加载一次）。

    词汇库在翻译期只读（引擎已跨并发 worker 共享同一实例），故跨线程共享安全。
    缓存键为 (主词汇库路径, 德语手册路径, 用户术语 revision)：静态 YAML 路径改动
    需重启进程；而用户纠错术语经管理员审核后 revision 自增，缓存键随之变化，
    下一次访问自动重载并合并新的已批准术语（免重启、跨进程一致的“自动刷新”）。
    """
    revision = 0
    if user_glossary is not None:
        try:
            revision = int(user_glossary.revision())
        except Exception:  # 存储异常时降级为无用户术语，绝不阻断翻译
            revision = 0
    key = (str(glossary_file), str(german_file), revision)
    cached = _GLOSSARY_CACHE.get(key)
    if cached is not None:
        return cached
    with _GLOSSARY_LOCK:
        cached = _GLOSSARY_CACHE.get(key)
        if cached is not None:
            return cached
        glossary = GlossaryManager()
        # 1) 主词汇库（中英日）
        glossary_path = Path(glossary_file)
        if not glossary_path.is_absolute():
            glossary_path = Path(__file__).parent.parent / glossary_path
        if glossary_path.exists():
            count = glossary.load_excel(glossary_path)
            logger.info(f"词汇库已加载: {count} 条术语")
        else:
            logger.warning(f"词汇库文件不存在: {glossary_path}")
        # 2) 德语词汇手册（中英德三语）
        if german_file:
            de_path = Path(german_file)
            if not de_path.is_absolute():
                de_path = Path(__file__).parent.parent / de_path
            if de_path.exists():
                de_count = glossary.load_german_handbook(de_path)
                logger.info(f"德语词汇手册已加载: {de_count} 条术语")
            else:
                logger.warning(f"德语词汇手册不存在: {de_path}")
        # 3) 用户纠错术语（仅已批准），在 prompt 注入与译后校验中优先覆盖同名基础术语
        if user_glossary is not None:
            try:
                active = user_glossary.active_entries()
            except Exception:
                active = []
            if active:
                user_count = glossary.add_user_entries(active)
                logger.info(f"用户纠错术语已合并: {user_count} 条 (revision={revision})")
        # 淘汰同路径旧 revision，避免多次审核后缓存无限增长
        for old_key in [k for k in _GLOSSARY_CACHE
                        if k[0] == key[0] and k[1] == key[1] and k != key]:
            _GLOSSARY_CACHE.pop(old_key, None)
        _GLOSSARY_CACHE[key] = glossary
        return glossary


class TranslationPipeline:
    """翻译流水线"""

    def __init__(self, config: AppConfig, user_glossary=None):
        self.config = config
        self._user_glossary = user_glossary
        self._glossary: Optional[GlossaryManager] = None
        self._engine: Optional[TranslationEngine] = None

    @property
    def glossary(self) -> GlossaryManager:
        """懒加载词汇库（主词汇库 + 德语词汇手册）；进程级缓存，跨实例复用。"""
        if self._glossary is None:
            self._glossary = _load_glossary(
                self.config.translation.glossary_file,
                getattr(self.config.translation, 'german_glossary_file', ''),
                self._user_glossary,
            )
        return self._glossary

    @property
    def engine(self) -> TranslationEngine:
        """懒加载翻译引擎"""
        if self._engine is None:
            llm = create_llm(self.config.active_llm)
            self._engine = TranslationEngine(
                llm=llm,
                glossary=self.glossary,
                batch_size=self.config.translation.batch_size,
                max_segment_chars=self.config.translation.max_segment_chars,
                skip_numeric=self.config.translation.skip_numeric,
                max_workers=self.config.translation.max_workers,
                timeout=self.config.translation.timeout,
            )
        return self._engine

    def translate_file(
        self,
        file_path: str,
        source_lang: str,
        target_lang: str,
        output_path: Optional[str] = None,
        progress_callback: Optional[ProgressCallback] = None,
        output_mode: str = "mono",
        watermark: Optional[WatermarkOptions] = None,
    ) -> dict:
        """
        翻译单个文件。

        Args:
            file_path: 输入文件路径
            source_lang: 源语言代码 (zh/en/de/ja)
            target_lang: 目标语言代码 (zh/en/de/ja)
            output_path: 输出路径 (None 则自动生成)
            progress_callback: 进度回调
            output_mode: 输出模式 "mono"(纯译文,默认) / "bilingual"(双语对照)
                         / "bilingual_lr"(双语左右分栏，仅 PDF 直接翻译有效)
            watermark: 可选水印跳过选项；None 表示不启用水印逻辑（等价旧行为）

        Returns:
            {success, output_path, stats, error}
        """
        file_path = Path(file_path)
        ext = file_path.suffix.lower()

        # 检查文件类型
        if ext not in TRANSLATOR_MAP:
            return {
                "success": False,
                "error": f"不支持的文件格式: {ext} (支持 .docx, .pptx, .xlsx, .pdf)",
            }

        # 生成输出路径
        if output_path is None:
            suffix = self.config.output.suffix
            output_dir = self.config.output.output_dir
            if output_dir:
                out_dir = Path(output_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
            else:
                out_dir = file_path.parent
            output_path = str(
                out_dir / f"{file_path.stem}{suffix}{ext}"
            )

        # PDF 预处理：先判断有无文字层
        #   - 无文字层（扫描件）→ 本地 OCR 重建为 DOCX 再翻译，统一输出 .docx
        #   - 有文字层 → 落到下方 PdfTranslator 直接翻译，输出 .pdf
        _temp_docx_path = None
        if ext == ".pdf":
            from backend.converter.ocr import pdf_has_text_layer, ocr_pdf_to_docx, OcrError, OcrEmptyError
            if not pdf_has_text_layer(file_path):
                if progress_callback:
                    progress_callback("检测到扫描件，正在本地OCR识别文字...", 0, 1)
                try:
                    _temp_docx_path = ocr_pdf_to_docx(
                        str(file_path), output_dir=str(Path(output_path).parent),
                        source_lang=source_lang)
                except OcrError as e:
                    logger.error(f"扫描件OCR失败: {e}")
                    return {
                        "success": False,
                        "error": str(e),
                        "error_code": "scan_unreadable" if isinstance(e, OcrEmptyError) else "ocr_failed",
                        "filename": file_path.name,
                    }
                file_path = Path(_temp_docx_path)
                ext = ".docx"
                output_path = str(Path(output_path).with_suffix(".docx"))
                logger.info(f"扫描件已OCR重建为DOCX: {file_path.name}")

        # 图片型 Word（内嵌整页扫描图、无可提取文字）→ 本地 OCR 重建后再翻译。
        # 仅对“原始上传即 .docx”生效（_temp_docx_path is None），避免对 PDF OCR 产物重复处理。
        if ext == ".docx" and _temp_docx_path is None:
            from backend.converter.ocr import (
                docx_has_text, ocr_docx_to_docx, OcrError, OcrEmptyError,
                docx_format_problem,
            )
            # 先按魔数判定真实格式：旧版 .doc 改名 .docx 或损坏包不应落到
            # docx_has_text 抛 OcrError 后被收敛成笼统“翻译失败”，而要给出可操作提示。
            _problem = docx_format_problem(file_path)
            if _problem is not None:
                logger.error(f"Word 文档无法解析({_problem}): {file_path.name}")
                return {
                    "success": False,
                    "error": ("文件实为旧版 Word(.doc) 或非标准 docx 包"
                              if _problem == "legacy_doc"
                              else "Word 文档已损坏或非标准 docx 包"),
                    "error_code": ("legacy_doc" if _problem == "legacy_doc"
                                   else "unreadable_docx"),
                    "filename": file_path.name,
                }
            try:
                _docx_has_text = docx_has_text(file_path)
            except OcrError as e:
                # 加密/权限等导致无法打开：同样返回专用错误码，避免冒泡成通用失败。
                logger.error(f"Word 文档无法打开: {e}")
                return {
                    "success": False,
                    "error": str(e),
                    "error_code": "unreadable_docx",
                    "filename": file_path.name,
                }
            if not _docx_has_text:
                if progress_callback:
                    progress_callback("检测到图片型 Word，正在本地OCR识别文字...", 0, 1)
                try:
                    _temp_docx_path = ocr_docx_to_docx(
                        str(file_path), output_dir=str(Path(output_path).parent),
                        source_lang=source_lang)
                except OcrError as e:
                    logger.error(f"图片型Word OCR失败: {e}")
                    return {
                        "success": False,
                        "error": str(e),
                        "error_code": "scan_unreadable" if isinstance(e, OcrEmptyError) else "ocr_failed",
                        "filename": file_path.name,
                    }
                file_path = Path(_temp_docx_path)
                logger.info(f"图片型Word已OCR重建为DOCX: {file_path.name}")

        # 左右分栏双语仅对 PDF 有效：其余情况（Word/PPT/Excel）无固定
        # 页面分栏概念，回落为普通双语对照。
        if output_mode == "bilingual_lr" and ext != ".pdf":
            output_mode = "bilingual"

        # 创建翻译器并执行
        translator_class = TRANSLATOR_MAP[ext]
        translator = translator_class(self.engine)

        try:
            stats = translator.translate(
                file_path=str(file_path),
                source_lang=source_lang,
                target_lang=target_lang,
                output_path=output_path,
                progress_callback=progress_callback,
                output_mode=output_mode,
                watermark=watermark,
            )

            return {
                "success": True,
                "output_path": output_path,
                "stats": stats,
                "filename": file_path.name,
                "file_type": ext,
            }
        except Exception as e:
            logger.error(f"翻译失败: {e}", exc_info=True)
            failure = {
                "success": False,
                "error": str(e),
                "filename": file_path.name,
            }
            # 特定业务异常（如 EmptyDocumentError）携带 error_code，供上层映射专用提示；
            # 原始异常文本仍不外泄给其他用户（仅写入 error 供日志/本人可见）。
            code = getattr(e, "error_code", None)
            if code:
                failure["error_code"] = code
            return failure
        finally:
            # 清理 OCR 重建产生的临时文件
            if _temp_docx_path is not None:
                try:
                    os.unlink(_temp_docx_path)
                except Exception:
                    pass

    def test_llm_connection(self) -> tuple[bool, str]:
        """
        测试 LLM 连接是否正常。

        Returns:
            (是否成功, 消息)
        """
        try:
            llm = create_llm(self.config.active_llm)
            response = llm.chat(
                [{"role": "user", "content": "请回复以下四个字: 连接成功"}],
                max_tokens=20,
                temperature=0.0,
            )
            if response:
                return True, f"连接成功: {response.strip()[:50]}"
            return False, "模型返回空响应"
        except Exception as e:
            return False, f"连接失败: {e}"

    def quick_check_model(self, timeout: int = 15) -> tuple[bool, str]:
        """
        翻译前快速预检模型连通性（短超时，避免用户长时间等待）。

        与 test_llm_connection 的区别：
        - 超时更短（15s vs 120s），快速失败
        - 请求更小（"hi", max_tokens=10）
        - 供翻译前自动调用，发现模型不可用时立即提示

        Returns:
            (是否可用, 消息)
        """
        try:
            llm = create_llm(self.config.active_llm)
            response = llm.chat(
                [{"role": "user", "content": "hi"}],
                max_tokens=10,
                temperature=0.0,
                timeout=timeout,
            )
            if response:
                return True, ""
            return False, "模型返回空响应，可能正在加载或资源不足"
        except Exception as e:
            err = str(e)
            if "timeout" in err.lower() or "timed out" in err.lower():
                return False, f"模型响应超时（{timeout}s），服务可能已宕机或过载"
            return False, f"模型不可用: {err}"

    def test_glossary(self) -> tuple[bool, str]:
        """
        测试词汇库是否已加载。

        Returns:
            (是否成功, 消息)
        """
        if self.glossary.is_loaded:
            return True, f"词汇库已加载: {self.glossary.entry_count} 条术语"
        return False, "词汇库未加载"
