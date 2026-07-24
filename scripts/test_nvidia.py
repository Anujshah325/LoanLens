import os
from dotenv import load_dotenv
from langchain_nvidia_ai_endpoints import ChatNVIDIA
from langchain_core.messages import HumanMessage

load_dotenv()

client = ChatNVIDIA(
  model="z-ai/glm-5.2",
  api_key=os.environ.get("NVIDIA_API_KEY"),
  temperature=0
)

try:
    response = client.invoke([HumanMessage(content="Hello")])
    print("Success:", response.content)
except Exception as e:
    print("Error:", str(e))
