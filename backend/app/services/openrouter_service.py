import httpx
import boto3
import json
import asyncio
from botocore.config import Config
from typing import Optional, Dict, Any
from app.config import settings
from app.utils.logger import logger
from app.repositories.prompt_repository import PromptRepository
from app.repositories.supabase import SupabaseService
from app.repositories.llm_records_repository import LLMRecordsRepository
from app.utils.decorators import retry_decorator
import requests

class OpenRouterService:
    # OpenRouter 配置
    API_URL = "https://openrouter.ai/api/v1/chat/completions"
    MODEL = "google/gemini-2.5-pro"  # OpenRouter模型
    
    # AWS Bedrock 配置
    # 文章总结使用 Claude Sonnet 5.5（adaptive thinking，effort=medium）
    BEDROCK_MODEL = "us.anthropic.claude-sonnet-5-5"
    # Sonnet 5.5 在本账号的 us-east-2 / us-east-1 被 Bedrock 账号级封锁（"not available for this account"），
    # 实测只有 us-west-2 可用，所以总结区域固定为 us-west-2。
    # 注意：不要改成 settings.AWS_BEDROCK_REGION，那是聊天（deepseek.py）共用的区域配置。
    BEDROCK_REGION = "us-west-2"
    # 思考档位：Sonnet 5.5 只支持 thinking.type=adaptive + output_config.effort，不再支持 temperature
    BEDROCK_EFFORT = "medium"
    # 实测 128000 非流式调用可用（输入与 max_tokens 之和不受 200K 限制）
    BEDROCK_MAX_TOKENS = 128000
    
    @staticmethod
    async def get_prompt_data(lang: str, channel: str = None, content: str = None) -> Optional[str]:
        """获取对应语言和内容类型的提示词
        
        Args:
            lang: 语言代码 ('zh' 或 'en')
            channel: 渠道类型 (如 'bilibili')
            content: 内容文本（用于游戏识别）
            
        Returns:
            Optional[str]: 提示词内容
        """
        try:
            # 如果是B站渠道且内容是游戏相关，使用游戏prompt
            if channel == "bilibili" and content and await OpenRouterService.is_game_content(content):
                prompt_type = f"game_summary_{lang}"
                logger.info(f"检测到B站游戏内容，使用游戏舆情分析prompt: {prompt_type}")
            else:
                prompt_type = f"summary_{lang}"
                
            prompt = await PromptRepository.get_prompt_by_type(prompt_type)
            if not prompt:
                logger.error(f"未找到类型为 {prompt_type} 的提示词")
                # 如果游戏prompt不存在，降级使用标准prompt
                if prompt_type.startswith('game_'):
                    logger.info("游戏prompt不存在，降级使用标准prompt")
                    standard_prompt_type = f"summary_{lang}"
                    prompt = await PromptRepository.get_prompt_by_type(standard_prompt_type)
                if not prompt:
                    return None
            return prompt.content
        except Exception as e:
            logger.error(f"获取提示词失败: {str(e)}")
            return None

    @staticmethod
    async def is_game_content(content: str) -> bool:
        """判断内容是否为游戏相关
        
        Args:
            content: 视频标题或内容
            
        Returns:
            bool: 是否为游戏相关内容
        """
        try:
            # 从内容中提取标题
            lines = content.split('\n')
            title = ""
            for line in lines:
                if line.startswith("标题:"):
                    title = line.replace("标题:", "").strip()
                    break
            
            if not title:
                return False
                
            # 游戏相关关键词匹配 - 如果匹配到明确的游戏关键词，直接返回True
            game_keywords = [
                "游戏", "玩游戏", "游戏评测", "游戏攻略", "游戏解说", "游戏直播", 
                "电竞", "手游", "端游", "网游", "游戏试玩", "游戏体验",
                "王者荣耀", "英雄联盟", "原神", "和平精英", "穿越火线",
                "我的世界", "迷你世界", "刺激战场", "绝地求生", "LOL",
                "DOTA", "CS", "守望先锋", "魔兽", "星际争霸", "炉石传说"
            ]
            
            # 检查标题是否包含游戏关键词
            if any(keyword in title for keyword in game_keywords):
                logger.info(f"通过关键词匹配识别为游戏内容: {title}")
                return True
            
            # 如果关键词没有匹配到，使用LLM进行判断
            logger.info(f"关键词未匹配，使用LLM判断游戏内容: {title}")
            
            llm_prompt = f"""请判断以下视频标题是否与游戏相关：

标题：{title}

请仅回答"是"或"否"。如果标题涉及电子游戏、游戏评测、游戏攻略、游戏解说、电竞、手机游戏、电脑游戏等内容，回答"是"，否则回答"否"。

回答："""

            # 调用 LLM 进行判断
            try:
                headers = {
                    "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"
                }
                
                request_data = {
                    "model": OpenRouterService.MODEL,
                    "messages": [
                        {"role": "user", "content": llm_prompt}
                    ],
                    "max_tokens": 10,  # 只需要回答"是"或"否"
                    "temperature": 0.1
                }
                
                response = requests.post(
                    OpenRouterService.API_URL,
                    headers=headers,
                    json=request_data,
                    timeout=30
                )
                
                if response.status_code == 200:
                    response_data = response.json()
                    if response_data.get('choices') and len(response_data['choices']) > 0:
                        llm_answer = response_data['choices'][0]['message']['content'].strip()
                        is_game = "是" in llm_answer
                        logger.info(f"LLM判断结果: {llm_answer} -> {'游戏内容' if is_game else '非游戏内容'}")
                        return is_game
                
                logger.warning("LLM判断失败，默认为非游戏内容")
                return False
                
            except Exception as llm_e:
                logger.error(f"LLM游戏内容判断失败: {str(llm_e)}")
                return False
                
        except Exception as e:
            logger.error(f"游戏内容判断失败: {str(e)}")
            return False

    @staticmethod
    def build_bedrock_request(prompt: str, content: str) -> Dict[str, Any]:
        """构建 Bedrock Sonnet 5.5 的 Messages API 请求体

        Sonnet 5.5 不接受 temperature；思考通过 adaptive + effort 控制。
        """
        return {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": OpenRouterService.BEDROCK_MAX_TOKENS,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": OpenRouterService.BEDROCK_EFFORT},
            "messages": [
                {
                    "role": "user",
                    "content": f"Please follow my requirement to summary the content\n\n{prompt}\n\n{content}"
                }
            ]
        }

    @staticmethod
    def extract_bedrock_text(response: Dict[str, Any]) -> str:
        """从 Bedrock 响应中提取文本

        开启思考后 content[0] 可能是 thinking 块（没有 text 字段），
        所以必须遍历并只拼接 type == "text" 的块。

        Raises:
            ValueError: 响应中没有任何文本块
        """
        blocks = (response or {}).get('content') or []
        texts = [b.get('text', '') for b in blocks if b.get('type') == 'text']
        text = ''.join(texts)
        if not text:
            block_types = [b.get('type') for b in blocks]
            raise ValueError(f"Bedrock响应中没有文本块，content块类型: {block_types}")
        return text

    @staticmethod
    @retry_decorator()
    async def call_bedrock_api(prompt: str, content: str, request_id: int, lang: str) -> Optional[Dict[str, Any]]:
        """调用 AWS Bedrock API (Claude Sonnet 5.5, medium effort)
        
        Args:
            prompt: 提示词
            content: 需要总结的内容
            request_id: 请求ID
            lang: 语言代码
            
        Returns:
            Optional[Dict[str, Any]]: API 返回的响应（转换为OpenRouter格式以保持兼容）
        """
        response_data = None
        error_msg = None
        request_data = None
        
        try:
            # 配置超时时间（长文本需要更长的处理时间）
            config = Config(
                read_timeout=300,  # 5分钟读取超时
                connect_timeout=60,
                retries={'max_attempts': 3}
            )
            
            # 创建Bedrock客户端
            bedrock_client = boto3.client(
                'bedrock-runtime',
                region_name=OpenRouterService.BEDROCK_REGION,
                aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
                aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
                config=config
            )
            
            # 构建请求数据 - 使用Messages API格式
            request_data = OpenRouterService.build_bedrock_request(prompt, content)
            
            logger.info(f"正在调用AWS Bedrock API...")
            logger.info(f"模型: {OpenRouterService.BEDROCK_MODEL}")
            logger.info(f"区域: {OpenRouterService.BEDROCK_REGION}")
            logger.info(f"思考档位: adaptive, effort={OpenRouterService.BEDROCK_EFFORT}")
            logger.info(f"输入内容长度: {len(content)} 字符")
            
            # boto3 同步调用必须放到线程池，否则会堵死整个 FastAPI 事件循环
            def _invoke_and_read():
                response = bedrock_client.invoke_model(
                    modelId=OpenRouterService.BEDROCK_MODEL,
                    body=json.dumps(request_data),
                    contentType="application/json"
                )
                return response['body'].read()

            response_body = await asyncio.to_thread(_invoke_and_read)
            bedrock_response = json.loads(response_body)
            
            # 记录token使用情况
            usage = bedrock_response.get('usage', {})
            if usage:
                thinking_tokens = (usage.get('output_tokens_details') or {}).get('thinking_tokens', 0)
                logger.info(f"Bedrock Token使用情况: 输入={usage.get('input_tokens', 0)}, "
                          f"输出={usage.get('output_tokens', 0)}, 思考={thinking_tokens}")
            
            stop_reason = bedrock_response.get('stop_reason')
            logger.info(f"Bedrock stop_reason: {stop_reason}")
            if stop_reason == 'max_tokens':
                logger.warning(f"Bedrock输出达到max_tokens上限({OpenRouterService.BEDROCK_MAX_TOKENS})，总结可能被截断")
            
            # 转换为OpenRouter格式以保持兼容性（只取text块，跳过thinking块）
            response_data = {
                'choices': [{
                    'message': {
                        'content': OpenRouterService.extract_bedrock_text(bedrock_response)
                    }
                }],
                'model': OpenRouterService.BEDROCK_MODEL,
                'usage': {
                    'prompt_tokens': usage.get('input_tokens', 0),
                    'completion_tokens': usage.get('output_tokens', 0),
                    'total_tokens': usage.get('input_tokens', 0) + usage.get('output_tokens', 0)
                }
            }
            
            logger.info(f"Bedrock API调用成功")
            return response_data
            
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Bedrock API调用异常: {error_msg}")
            raise e
            
        finally:
            # 记录调用结果
            await LLMRecordsRepository.create_record(
                request_id=request_id,
                provider="bedrock",
                model=OpenRouterService.BEDROCK_MODEL,
                prompt_type=f"summary_{lang}",
                input_content=request_data,
                output_content=response_data,
                error_message=error_msg
            )

    @staticmethod
    @retry_decorator()
    async def call_openrouter_api(prompt: str, content: str, request_id: int, lang: str) -> Optional[Dict[str, Any]]:
        """调用 OpenRouter API
        
        Args:
            prompt: 提示词
            content: 需要总结的内容
            request_id: 请求ID
            lang: 语言代码
            
        Returns:
            Optional[Dict[str, Any]]: API 返回的原始响应
            
        Raises:
            Exception: API调用失败时抛出异常
            
        Note:
            2024-03-14: 第三次重试时使用beta模型
        """
        response_data = None
        error_msg = None
        
        try:
            headers = {
                "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"
            }
            
            request_data = {
                "model": OpenRouterService.MODEL,
                "messages": [
                    {
                        "role": "user",
                        "content": "Please follow my requirement to summary the content"
                    },
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "text",
                                "text": prompt
                            },
                            {
                                "type": "text",
                                "text": content
                            }
                        ]
                    }
                ],
                "provider": {
                    "order": [
                      "Amazon Bedrock",
                      "Google"
                    ],
                    "allow_fallbacks": False
                },
                "temperature": 0.1
            }
            
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    OpenRouterService.API_URL,
                    headers=headers,
                    json=request_data,
                    timeout=60.0
                )
                
                response_data = response.json()
                
                # 检查错误响应
                if 'error' in response_data:
                    # 2024-03-14: 添加完整的响应数据日志
                    logger.error(f"API完整响应数据: {response_data}")
                    
                    error_info = response_data['error']
                    error_code = error_info.get('code', 0)
                    error_message = error_info.get('message', 'Unknown error')
                    metadata = error_info.get('metadata', {})
                    # 2024-03-14: 添加provider信息到错误日志
                    provider = response_data.get('provider', 'Unknown provider')
                    
                    error_msg = (
                        f"OpenRouter API调用失败: \n"
                        f"错误码: {error_code}\n"
                        f"错误信息: {error_message}\n"
                        f"Provider: {provider}\n"
                        f"元数据: {metadata}"
                    )
                    logger.error(error_msg)
                    raise Exception(error_msg)
                
                # 检查响应状态码
                if response.status_code == 200:
                    logger.info(f"OpenRouter API调用成功: {response_data}")
                    return response_data
                else:
                    error_msg = f"OpenRouter API调用失败: HTTP状态码 {response.status_code}"
                    logger.error(error_msg)
                    raise Exception(error_msg)
                
        except Exception as e:
            error_msg = str(e)
            logger.error(f"OpenRouter API调用异常: {error_msg}")
            raise e
            
        finally:
            # 无论成功失败都记录调用结果
            await LLMRecordsRepository.create_record(
                request_id=request_id,
                provider="openrouter",
                model=OpenRouterService.MODEL,
                prompt_type=f"summary_{lang}",
                input_content=request_data,  # 存储完整的请求数据
                output_content=response_data,  # 存储完整的响应数据
                error_message=error_msg
            )

    @staticmethod
    def validate_api_response(response: Optional[Dict[str, Any]], lang: str) -> Optional[str]:
        """验证API响应的有效性并提取内容
        
        Args:
            response: API的原始响应
            lang: 语言代码 ('zh' 或 'en')
            
        Returns:
            Optional[str]: 提取的内容摘要，验证失败返回None
            
        Raises:
            ValueError: 当内容长度不足时抛出异常
        """
        try:
            if not response:
                return None
                
            if 'choices' not in response or not response['choices']:
                logger.error("API响应中未找到choices字段")
                return None
                
            content = response['choices'][0].get('message', {}).get('content')
            if not content:
                logger.error("API响应中未找到content内容")
                return None
            
            # 根据语言类型计算内容长度
            if lang == 'zh':
                # 计算中文字符数（去除空白字符）
                char_count = len([c for c in content if not c.isspace()])
                min_length = 100  # 中文最少200字
                if char_count < min_length:
                    error_msg = f"Summary content too short, current character count: {char_count}, minimum required: {min_length} characters"
                    logger.error(error_msg)
                    raise ValueError(error_msg)
            else:
                # 计算英文单词数
                word_count = len(content.split())
                min_length = 100  # 英文最少100词
                if word_count < min_length:
                    error_msg = f"Summary content too short, current word count: {word_count}, minimum required: {min_length} words"
                    logger.error(error_msg)
                    raise ValueError(error_msg)
                
            return content
            
        except Exception as e:
            logger.error(f"验证API响应失败: {str(e)}")
            raise e

    @staticmethod
    async def save_summary_result(article_id: int, content: str, lang: str) -> bool:
        """保存摘要结果到数据库
        
        Args:
            article_id: 文章ID
            content: 摘要内容
            lang: 语言代码
            
        Returns:
            bool: 保存是否成功
        """
        try:
            await SupabaseService.create_article_sections(article_id, [
                {
                    'article_id': article_id,
                    'content': content,
                    'language': lang,
                    'section_type': '总结'
                }
            ])
            return True
        except Exception as e:
            logger.error(f"保存摘要结果失败: {str(e)}")
            raise e

    @staticmethod
    async def save_additional_processing_result(article_id: int, content: str, lang: str) -> bool:
        """保存额外补充结果到数据库
        
        Args:
            article_id: 文章ID
            content: 额外补充内容
            lang: 语言代码
            
        Returns:
            bool: 保存是否成功
        """
        try:
            await SupabaseService.create_article_sections(article_id, [
                {
                    'article_id': article_id,
                    'content': content,
                    'language': lang,
                    'section_type': '额外补充'
                }
            ])
            return True
        except Exception as e:
            logger.error(f"保存额外补充结果失败: {str(e)}")
            raise e

    @staticmethod
    def extract_summary_content(content: str) -> Optional[str]:
        """从内容中提取Summary部分
        
        Args:
            content: 原始内容
            
        Returns:
            Optional[str]: 提取的Summary内容，如果没有找到返回None
        """
        try:
            # 查找开始和结束标记
            start_marker = "## Summary"
            end_marker = "## End"
            
            start_index = content.find(start_marker)
            end_index = content.find(end_marker)
            
            if start_index == -1 or end_index == -1:
                logger.error("未找到完整的Summary标记")
                return None
                
            # 提取Summary内容（不包含标记本身）
            summary_content = content[start_index + len(start_marker):end_index].strip()
            
            if not summary_content:
                logger.error("提取的Summary内容为空")
                return None
                
            return summary_content
            
        except Exception as e:
            logger.error(f"提取Summary内容失败: {str(e)}")
            return None

    @staticmethod
    def extract_additional_processing_content(content: str) -> Optional[str]:
        """从内容中提取Additional Processing部分
        
        Args:
            content: 原始内容
            
        Returns:
            Optional[str]: 提取的Additional Processing内容，如果没有找到返回None
        """
        try:
            start_marker = "## Additional Processing"
            
            start_index = content.find(start_marker)
            
            if start_index == -1:
                logger.info("未找到Additional Processing标记")
                return None
                
            # 提取从Additional Processing开始到文档结尾的内容
            additional_content = content[start_index + len(start_marker):].strip()
            
            if not additional_content:
                logger.info("Additional Processing内容为空")
                return None
                
            return additional_content
            
        except Exception as e:
            logger.error(f"提取Additional Processing内容失败: {str(e)}")
            return None

    @staticmethod
    def preprocess_api_response(response: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """预处理API响应内容
        
        Args:
            response: API的原始响应
            
        Returns:
            Optional[Dict[str, Any]]: 预处理后的响应，失败返回None
        """
        try:
            if not response:
                return None
                
            # 1. 检查响应格式
            if not isinstance(response, dict):
                logger.error("API响应格式错误，预期为字典类型")
                return None
            
            # 2. 检查必要字段
            required_fields = ['choices', 'model', 'usage']
            for field in required_fields:
                if field not in response:
                    logger.error(f"API响应缺少必要字段: {field}，完整响应内容: {response}")
                    return None
            
            # 3. 检查并记录token使用情况
            usage = response.get('usage', {})
            if usage:
                logger.info(f"Token使用情况: 完成={usage.get('completion_tokens', 0)}, "
                          f"提示={usage.get('prompt_tokens', 0)}, "
                          f"总计={usage.get('total_tokens', 0)}")
            
            # 4. 检查响应模型是否匹配
            if response.get('model') != OpenRouterService.MODEL:
                logger.warning(f"响应模型不匹配: 预期={OpenRouterService.MODEL}, "
                             f"实际={response.get('model')}")
            
            # 5. 处理响应内容中的特殊字符和格式
            if response.get('choices') and response['choices'][0].get('message', {}).get('content'):
                content = response['choices'][0]['message']['content']
                # 清理内容中的特殊字符
                content = content.strip()
                
                # 提取Summary部分
                summary_content = OpenRouterService.extract_summary_content(content)
                if not summary_content:
                    return None
                
                # 更新处理后的内容
                response['choices'][0]['message']['content'] = summary_content
                
                # 存储完整的原始内容，供后续Additional Processing提取使用
                response['full_content'] = content
            
            return response
            
        except Exception as e:
            logger.error(f"预处理API响应失败: {str(e)}")
            raise e

    @staticmethod
    async def translate_and_save_summary(article_id: int, summary_content: str) -> None:
        """将英文总结翻译成中文并保存
        
        Args:
            article_id: 文章ID
            summary_content: 英文总结内容
            
        Note:
            2024-03-14: 新增自动翻译功能
        """
        try:
            # 构造翻译的system prompt
            system_prompt = """你是一位专业的翻译专家，擅长将英文准确流畅地翻译成中文。请遵循以下要求：

1. 保持原文的格式结构完全不变，包括markdown格式、缩进、换行等
2. 准确传达原文的专业术语和技术内容
3. 保持原文的段落结构和标题层级
4. 对于数字、日期、百分比等内容保持原样
5. 翻译时要注意上下文连贯性，使用恰当的中文表达
6. 保持专业性的同时确保中文表达通顺自然
7. 对于专有名词，第一次出现时可以保留英文原文，后续使用中文译名

请将以下内容翻译成中文："""

            # 调用deepseek进行翻译
            headers = {
                "Authorization": f"Bearer {settings.OPENROUTER_API_KEY}"
            }
            
            request_data = {
                "model": "deepseek/deepseek-chat",
                "messages": [
                    {
                        "role": "system",
                        "content": system_prompt
                    },
                    {
                        "role": "user",
                        "content": summary_content
                    }
                ],
                "max_tokens": 3000,
                "temperature": 0.1,
                "provider": {
                    "order": [
                      "Fireworks",
                      "DeepInfra"
                    ],
                    "allow_fallbacks": True
                }
            }
            
            # 调用deepseek进行翻译
            logger.info(f"开始调用翻译API，使用模型: {request_data['model']}")
            logger.info(f"翻译内容长度: {len(summary_content)} 字符")
            
            async with httpx.AsyncClient() as client:
                try:
                    response = await client.post(
                        OpenRouterService.API_URL,
                        headers=headers,
                        json=request_data,
                        timeout=30.0
                    )
                    logger.info(f"翻译API响应状态码: {response.status_code}")
                    logger.info(f"翻译API原始响应: {response.text}")
                    
                    response_data = response.json()
                    logger.info(f"翻译API响应数据: {response_data}")
                    
                    if response.status_code == 200 and 'choices' in response_data:
                        translated_content = response_data['choices'][0]['message']['content']
                        logger.info(f"翻译成功，翻译后内容长度: {len(translated_content)} 字符")
                        # 保存中文翻译结果
                        await OpenRouterService.save_summary_result(article_id, translated_content, 'zh')
                        logger.info(f"英文总结已成功翻译并保存为中文版本: article_id={article_id}")
                    else:
                        logger.error(f"翻译API调用失败: {response_data}")
                except Exception as e:
                    logger.error(f"翻译API请求过程中发生错误: {str(e)}", exc_info=True)
                    
        except Exception as e:
            # 翻译失败不影响主流程
            logger.error(f"翻译英文总结到中文时发生错误: {str(e)}")

    @staticmethod
    async def get_summary(content: str, request_id: int, article_id: int, lang: str) -> Optional[str]:
        """获取内容总结的主方法
        
        Args:
            content: 需要总结的内容
            request_id: 请求ID  
            article_id: 文章ID
            lang: 语言代码
            
        Returns:
            Optional[str]: 总结结果，如果失败返回 None
        """
        try:
            # 获取文章信息以获取channel
            article = await SupabaseService.get_article_by_id(article_id)
            channel = article.get('channel') if article else None
            
            # 1. 获取提示词（传入channel和content信息）
            prompt = await OpenRouterService.get_prompt_data(lang, channel, content)
            if not prompt:
                raise Exception("获取提示词失败")
            
            # 2. 根据配置选择调用哪个API
            provider = settings.LLM_SUMMARY_PROVIDER
            logger.info(f"使用 {provider} 进行文章总结")
            
            if provider == "bedrock":
                api_response = await OpenRouterService.call_bedrock_api(prompt, content, request_id, lang)
            else:
                api_response = await OpenRouterService.call_openrouter_api(prompt, content, request_id, lang)
            
            # 3. 预处理响应
            processed_response = OpenRouterService.preprocess_api_response(api_response)
            if not processed_response:
                raise Exception("预处理API响应失败")
            
            # 4. 验证响应
            summary_content = OpenRouterService.validate_api_response(processed_response, lang)
            if not summary_content:
                raise Exception("验证API响应失败")
            
            # 5. 保存结果
            await OpenRouterService.save_summary_result(article_id, summary_content, lang)
            
            # 6. 保存完整的LLM返回内容到detailed_content_zh字段
            if 'full_content' in processed_response:
                try:
                    await SupabaseService.update_detailed_content(
                        request_id=request_id,
                        detailed_content={'full_response': processed_response['full_content']},
                        language=lang
                    )
                    logger.info(f"完整LLM返回内容已保存到数据库: request_id={request_id}, lang={lang}")
                except Exception as e:
                    logger.error(f"保存完整LLM返回内容失败: {str(e)}")
            
            # 7. 提取并保存Additional Processing内容
            if 'full_content' in processed_response:
                additional_content = OpenRouterService.extract_additional_processing_content(processed_response['full_content'])
                if additional_content:
                    await OpenRouterService.save_additional_processing_result(article_id, additional_content, lang)
                    logger.info(f"Additional Processing内容已保存: article_id={article_id}, lang={lang}")
            
            return summary_content 

        except Exception as e:
            logger.error(f"获取总结失败: {str(e)}")
            return None
