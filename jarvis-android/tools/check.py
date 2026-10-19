"""Run JVM checks after build; optionally check the real ONNX streaming contract."""
from pathlib import Path
import os
import subprocess
import re
import zipfile
import hashlib

ROOT=Path(__file__).resolve().parents[1]
TOOLS=ROOT.parent/".tmp/jess-build-tools"
JDK=TOOLS/"jdk/jdk-21.0.12.1+1/bin"
classes=ROOT/"build/classes"
check_classes=ROOT/"build/checks"; check_classes.mkdir(exist_ok=True)
cp=os.pathsep.join(map(str,[classes,TOOLS/"platform/android-36/android.jar",TOOLS/"onnxruntime.jar"]))
subprocess.run([str(JDK/"javac.exe"),"-encoding","UTF-8","-cp",cp,"-d",str(check_classes),*[str(p) for p in ROOT.glob("tests/**/*.java")]],check=True)
subprocess.run([str(JDK/"java.exe"),"-cp",str(check_classes)+os.pathsep+cp,"VoiceRecoveryCheck"],check=True)

try:
    import onnxruntime as ort
    import numpy as np
except ImportError:
    print("ONNX runtime check skipped: install onnxruntime==1.22.0 in the validation environment")
else:
    session=ort.InferenceSession(str(TOOLS/"silero_vad.onnx"),providers=["CPUExecutionProvider"])
    state=np.zeros((2,1,128),np.float32)
    for _ in range(16):
        probability,state=session.run(None,{"input":np.zeros((1,576),np.float32),"state":state,"sr":np.array(16000,np.int64)})
        assert probability.shape==(1,1) and state.shape==(2,1,128) and np.isfinite(state).all()
    assert 0<=float(probability[0,0])<.1
    print("Silero model: streaming state, scalar sample rate, context and silence check passed")

for owner in ["uz/flow/jarvis/ui/AssistantUi","uz/flow/jarvis/Overlay"]:
    refs=set()
    for path in (ROOT/"build/decoded").glob("smali*/**/*.smali"):
        refs.update(re.findall("L"+re.escape(owner)+r";->([^\s(]+)(\([^\n]*?\)[^\s]+)",path.read_text(encoding="utf-8")))
    output=subprocess.check_output([str(JDK/"javap.exe"),"-p","-s","-classpath",str(classes),owner.replace("/",".")],text=True)
    methods=set(); previous=None
    for line in output.splitlines():
        if "descriptor:" in line:
            if previous:
                name=previous.split("(")[0].split()[-1].split(".")[-1]
                if name==owner.split("/")[-1]:name="<init>"
                methods.add((name,line.split("descriptor:")[1].strip()))
            previous=None
        elif "(" in line:previous=line.strip()
    assert refs<=methods,(owner,refs-methods)
    print("Exact public ABI passed:",owner,len(refs),"method references")

apk=ROOT/"dist/JES-2.28-preview.apk"
with zipfile.ZipFile(apk) as archive:
    assert len(archive.namelist())==len(set(archive.namelist()))
    assert hashlib.sha256(archive.read("assets/silero_vad.onnx")).hexdigest()=="1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
    assert "assets/licenses/silero-vad.txt" in archive.namelist()
    assert all(i.compress_type==0 for i in archive.infolist() if i.filename.startswith("lib/") and i.filename.endswith(".so"))
permissions=subprocess.check_output([str(TOOLS/"build-tools/android-16/aapt2.exe"),"dump","permissions",str(apk)],text=True)
assert "uz.flow.jes.DYNAMIC_RECEIVER" not in permissions
assert "uz.flow.jes.preview.DYNAMIC_RECEIVER" in permissions
print("Preview permission isolation, VAD asset, license and native-library packaging passed")
