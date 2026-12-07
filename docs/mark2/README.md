# Mark2 baseline decision and execution plan

この資料だけを確認すれば、採用したbaseline、選定理由、AWS東京リージョンでの費用、実行前の確認事項と実行方法が分かるように情報を集約している。細かな変更経緯はgitとPRの履歴を参照する。

## 採用したprimary baseline

個人研究のprimary baselineとして、`Qwen/Qwen3.5-9B`を採用する。モデル選定と有料実行方針は2026-09-15にPR #31でHuman承認された。モデルは**採用済み、実機評価は未実行**である。

採用理由は次のとおり。

- 公開重みかつApache-2.0で、内部componentを変更する実験ができる
- 公式公表値はMMLU-Pro 82.5、GPQA Diamond 81.7で、小型ながら比較対象として十分に強い候補である
- BF16 weightは約19.3 GBで、L4 24 GB 1基に収まる見込みがある
- AWS東京リージョンのOn-Demandを数時間だけ利用でき、個人でも失敗・修正・再実行を繰り返しやすい

9BでGoal達成を確定するわけではない。Qwen3.5-4Bは安価なコード疎通用、Qwen3.8-27Bは9Bで有望だった仮説のscale-up確認用とし、proxyの結果をprimaryの改善とは扱わない。

| 候補 | BF16 weight / 構造 | 位置づけ |
|---|---:|---|
| Qwen3.5-4B | 9.33 GB / dense 4.66B | 安価だがprimaryには能力余裕が小さい。疎通用proxy |
| **Qwen3.5-9B** | **19.32 GB / dense 9.65B** | **品質、費用、単一GPUでの変更容易性の均衡がよい。primary推奨** |
| Qwen3.5-35B-A3B | 71.93 GB / MoE 35.95B | 介入とweight配置が複雑で初期反復に不向き |
| Qwen3.8-27B | 55.62 GB / dense 27.78B | H100級が必要。少数の有望仮説のscale-up確認用 |
| DeepSeek-V3 / Kimi-K2 | 約689 GB / 約1.03 TB / 大規模MoE | 16 GPU級で個人研究の反復用primaryには不向き |

weight容量は2026-09-13にpinned Hugging Face repository metadataから確認したtensor storageで、KV cache、activation、CUDA context等は含まない。provider公表benchmarkは条件がこのrepositoryのpilotと異なるため、能力帯の確認にだけ使う。

## 固定GPU instanceと運用境界

Mark2はHumanが用意した既存GPU EC2を再利用する。機械可読なsource of truthは [`mark2/configs/gpu_instance.json`](../../mark2/configs/gpu_instance.json) であり、regionは`ap-northeast-1`、instance IDは`i-0fb8c2572680019af`に固定する。CLI引数や環境変数で別targetへ切り替えられない。target変更はconfigとvalidatorを更新するreview可能なRepository変更として行う。

2026-10-10にinstanceを起動せずread-only APIだけで確認したinventoryは次のとおり。credential、account ID、private network情報、volume IDは記録しない。

| 項目 | 確認結果 |
|---|---|
| EC2 state | `stopped` |
| AMI ID | `ami-0018e78b14211afb1` |
| instance type / architecture | `g6.2xlarge` / `x86_64` |
| root device | `/dev/sda1`、EBS 1本、termination時削除=true |
| AMI name | `ec2:DescribeImages`権限不足のため未検証 |
| volume type / size / encryption | `ec2:DescribeVolumes`権限不足のため未検証 |
| SSM登録・ping状態 | `ssm:DescribeInstanceInformation`権限不足のため未検証 |
| guest OS / kernel / Python | stoppedのため未検証 |
| NVIDIA driver / CUDA / GPU型・VRAM | stoppedのため未検証 |
| SSM Agent version | stoppedかつSSM照会権限不足のため未検証 |

未検証項目を推測で固定しない。次に固定targetを起動するpreliminary qualification sessionで、`run-command inventory`を実行する。その出力が[`qwen35_9b_l4_profile.json`](../../mark2/configs/qwen35_9b_l4_profile.json)と一致するか確認し、不一致ならmodel/datasetを取得せず停止する。AMI nameとvolume構成は必要なread-only権限が付与された後に再取得する。

Issue #78の実機試行は、guestの`PATH`上で`amazon-ssm-agent`を解決できず失敗した結果のままであり、成功扱いに変更しない。inventoryのguest情報（OS、kernel、Python、GPU/CUDA）は固定allowlistのRun Commandで取得する一方、SSM Agent versionとplatform情報は同じ固定targetの`DescribeInstanceInformation` managed-instance metadataをsource of truthとする。`run-command`は送信直前にrecord、Online状態、非空で妥当なAgentVersionを検証し、成功JSONでは`command_result`と`managed_instance_provenance`を分けて記録する。Issue #78と同じ実機条件での再試行は本変更では実施せず、別Issueとして最新状態から判断する。

Repositoryが現在実装するAWS操作は、固定targetの`status`、通常の`start`/`stop`、allowlist済みSSM Run Command、SSM Session Managerである。terminate、reboot、強制stop、構成・権限変更、SSH fallbackは実装しない。各actionはEC2とSSMから返ったinstance IDを固定値と照合し、複数件、ID不一致、terminated、不明state、SSM offline、権限エラー、timeoutでfail closedする。別instance、別region、別接続方式へfallbackしない。start要求後の有限な収束待ちに限り、EC2 `pending`を未完了状態として扱う。

固定targetのEC2応答が検証済みの`stopped`である場合に限り、SSM managed-instance一覧の0件は停止中にrecordが掲載されない状態として一般操作で受理する。このとき`status`と`stop`のJSONは`ssm.record_present`を`false`として返し、SSMのID、ping状態、agent情報を捏造しない。追加の例外として、固定targetへのstart要求後の内部waitだけは、正常なSSM照会結果0件とEC2 `pending`または`running`の組合せを未完了snapshotとして既存の10分timeout内で再照会する。一般の`status`、start前検査、`run-command`、`session`、`stop`では、EC2が`stopped`以外のrecord不在は引き続きnon-zeroとなる。

`start`が成功するのは、EC2 `running`かつ同じ固定targetのSSM recordが`Online`であると確認できた場合だけである。record不在または`Offline`等のままtimeoutした場合は最後の未完了状態を示してnon-zeroとなり、実行可能なsnapshotを捏造しない。SSM API・credential・network timeout、SSMの不正応答・複数件・ID不一致、EC2の禁止・不明stateはstart中もretry可能なrecord不在へ変換せず、即時にfail closedする。

`start`は課金を開始する。固定instanceにはHumanがRepository外で管理する、起動から4時間後の強制停止機構がある。作業者はread-onlyで確認可能なら開始前にその有効性を確認し、確認手段がなければその事実をIssueへ記録して作業を続ける。この外部guardrailに依存してinstanceを放置せず、session終了時には通常の`stop`を実行し、続けて`status`で`stopped`を確認する責任を持つ。

必要な実行権限は固定targetに対するEC2状態参照・start・通常stopと、SSM managed-instance参照・Run Command・Session Managerである。EC2操作、SSM managed-instance照会、Session ManagerはAWS CLIを使い、Run Commandの`SendCommand` / `GetCommandInvocation`だけは`mark2/requirements.txt`で固定したBoto3/Botocore clientを使う。SDK clientは東京region、固定target、`AWS-RunShellScript`、Repository allowlist、15分timeoutに閉じ、標準retryを初回を含む合計最大3回、接続10秒・read 30秒に制限する。別transportへfallbackしない。AWS CLI、固定済みSDK依存、Session Manager pluginが利用可能でなければ停止する。SSH用inbound ruleや永続keyは不要である。

## 固定する評価条件

機械可読なsource of truthは [`mark2/configs/qwen35_9b_mmlu.json`](../../mark2/configs/qwen35_9b_mmlu.json) である。

- Model: `Qwen/Qwen3.5-9B` revision `c202236235762e1c871ad0ccb60c8ee5ba337b9a`
- Dataset: `cais/mmlu` revision `c30699e8356da336a370243923dbaf21066bb9fe`、`all/test`
- Sample: question・choices・answerのhash順で固定した100問
- Prompt: zero-shot multiple choice、公式chat template、thinking無効
- Generation: BF16、無量子化、greedy、seed `20260913`、入力2,048 tokens以下、出力最大4 tokens
- Metric: 最初の独立したA〜Dを採用するexact-match accuracy。parse不能は不正解
- 再現条件: 独立2 runでcontract、question hashと予測列が同一、accuracy差0.0

各runはcommit、作業ツリー、環境、依存、GPU、source hash、時間、peak memory、予測、metric、成否をrun ID別artifactへ保存する。作業ツリーはtracked・staged変更だけでなく、Gitがignoreしていないuntracked fileとdirectoryも含めて空でなければならない。artifact、virtual environment、log、bytecode等の生成物境界はRepositoryの`.gitignore`に従う。source snapshotにはrunnerが直接実行・importする`mark2/__init__.py`、`config.py`、`environment.py`、`dependency_lock.py`、`run.py`、direct requirements、dependency lock、hash付きrequirements、execution profileを保存する。mock結果は`mock-only`、未実行の実機結果は`unverified`として区別する。

execution profileの7件のexact pinはmodel/dataset取得前に期待versionを判定するdirect dependency gateである。これとは別に、Python packaging metadataから隔離環境内の全installed distributionをcanonical project nameとversionの整列済みinventoryとして収集し、preflightの`observed.distribution_inventory`とrun manifestの`environment.distribution_inventory`へ保存する。metadata取得失敗、不正または空のname/version、canonical name重複はclean evidenceへ変換せず失敗する。transformers preflightはRepositoryのlock pairを検証し、そこから導出した全82 distributionの期待name/version inventoryと実測inventoryの完全一致をmodel/dataset取得前に要求する。追加、欠落、version差は`distribution_inventory_difference`へmachine-readableに保存し、7件のdirect pinだけが一致してもfail closedとなる。lock外の`pip`等の構築toolも黙示的には許容せず、runtimeに残すならdependency lockのreview済み変更が必要である。

run manifestとpreflightは、検証した`dependency-lock.json`のcanonical JSON SHA-256を`dependency_lock_sha256`として保存する。qualificationは各artifact内のsource snapshotに保存されたlock、direct requirements、hash付きrequirements、execution profileを再検証し、その期待inventory、manifest/preflightのhash宣言、両方の実測inventoryが一致することを要求する。source snapshot自体はrecorded commitの同じfile hashへ結び付けられる。baseline 2 runまたはcontrolled experiment 4 runが同じ未承認distribution差を共有していても、run間一致を承認の代用にはせず不適格とする。列挙順だけの違いは正規化するが、追加・欠落・version差、hash宣言欠落、保存sourceまたはrecorded commitの改ざんは拒否される。

## 固定targetのPython dependency lock

[`dependency-lock.json`](../../mark2/dependency-lock.json) は、固定targetであるLinux x86_64 / CPython 3.14（manylinux_2_28を互換性上限とするwheel集合）について、7件のdirect pinからpip 26.0が解決した全distribution、resolver metadata由来の依存edge、選択wheelのPyPI URLとSHA-256、target・source・resolver入力を固定するmachine-readable source of truthである。validatorは依存edgeからdirect rootのclosureを再計算し、欠落と到達不能entryを拒否する。またwheel filenameのproject/versionをentryへ結び付け、Python ABIとplatform tagが固定targetに適合することを検査する。[`requirements.lock`](../../mark2/requirements.lock) は同じ内容を`pip --require-hashes`で直接利用するための派生fileで、validatorが全name/version/hashの完全一致を検査する。sdist、editable/local/VCS URL、追加index、hashなしentryは許可しない。

役割は次のように分離する。

- `requirements.txt`とexecution profile: model/dataset取得前に照合する7件のdirect dependency gate
- `dependency-lock.json`と`requirements.lock`: 固定targetの隔離環境を同じtransitive closureと承認済みwheel contentから再構築し、runtime gateの期待inventoryを導出する入力
- preflight/manifestのdistribution inventoryとlock SHA-256: 実際にrunした全distributionと、適用した承認済みlockを残す実測・identity証拠

環境構築は固定target上のLinux x86_64 / CPython 3.14 interpreterから行う。そのinterpreterに外部builderとしてpip 26.0を用意するが、runtime環境自体は`venv --without-pip`で作り、pipを含むbuild toolをseedしない。構築入口はlock pair、target identity、builder pip、既存でないdestinationをnetwork accessとdestination作成より前に検証する。builder pipのversion確認、venv作成、installはいずれもinterpreterの`-I`で起動し、`PYTHONPATH`・`PYTHONHOME`・`PYTHONUSERBASE`を除去した同じ環境を使うため、current directory、user site、外部moduleはpipやvenvのmodule解決に介入できない。さらに継承した全`PIP_*`変数を除去し、`PIP_CONFIG_FILE=/dev/null`をpipに有効な形で渡すことで、system・user・siteのconfiguration fileとenvironmentから別index、find-links、proxy、credentialが混入する経路を無効化する。外部pipはshellを介さず、公開PyPI、binary-only、hash必須、dependency解決無効で、review済み82件だけを一時環境へ導入する。pipへ渡すrequirementsは検証済みlock objectからtool所有の一時pathへ生成するため、検証後にRepository側の`requirements.lock`が差し替えられてもinstall入力にはならない。一時requirementsはinstall成功後に削除し、完成runtimeへ残さない。

install後は一時環境のinterpreter自身が全distribution metadataを列挙し、lock由来のcanonical name / exact version inventoryと完全一致した場合だけdestinationへ公開する。追加、欠落、version差、不正metadataは失敗となる。公開はLinuxのatomic no-replace renameを使うため、構築中に別processがdestinationを作成しても置換せず失敗する。失敗時は入口が所有する同一parent内の`.NAME.building-*`だけを削除し、不完全な環境をdestinationとして残さない。cleanup自体が失敗した場合はpathを含むerrorで停止するため、手動確認なしに再実行しない。

```bash
python3 -m mark2.run check-dependency-lock
python3 -m pip --version  # 固定targetのbuilder pip 26.0
python3 -m mark2.run build-runtime --destination /absolute/existing-parent/mark2-runtime
```

成功時のJSONはdependency lock SHA-256、builder/target interpreter identity、82件のpackage count、公開したabsolute destinationを返す。以後のpreflightとrunは公開済みruntimeのinterpreterから実行する。

```bash
/absolute/existing-parent/mark2-runtime/bin/python -m mark2.run preflight \
  --expected-commit "$(git rev-parse HEAD)"
/absolute/existing-parent/mark2-runtime/bin/python -m mark2.run run \
  --backend transformers \
  --expected-commit "$(git rev-parse HEAD)"
```

direct requirements、Python/OS/architecture/glibc、index/source境界のいずれかを変更する場合はlockを明示的に再生成し、82件のclosure、依存edge、version、wheel filename、URL、hashのdiffをreviewする。生成環境にはpip 26.0を用意し、Repository rootでlock自身に記録された引数配列をshell解釈なしで実行してreportを作り、そのreportから2つのlock fileを生成する。

```bash
python3 -m pip --version  # pip 26.0であることを確認
python3 - <<'PY'
import json
import subprocess

lock = json.load(open("mark2/dependency-lock.json", encoding="utf-8"))
subprocess.run(lock["generator"]["command"], check=True)
PY
python3 scripts/generate_mark2_dependency_lock.py /tmp/mark2-pip-report.json
python3 -m mark2.run check-dependency-lock
git diff -- mark2/dependency-lock.json mark2/requirements.lock
```

generatorはruntimeやpreflightで起動せず、lockを自動更新しない。再生成時は公開PyPIだけを使い、private indexやcredentialを追加しない。

## Controlled experiment contract

variantを実行する前に、baseline評価契約とは別のcontrolled experiment contractを作成する。形式例は [`mark2/configs/experiment_contract_example.json`](../../mark2/configs/experiment_contract_example.json) である。この例はvalidatorとartifact記録の確認専用であり、実際の脳科学的仮説、variant結果、仮説支持を表さない。

最初に検証する仮説は、予測符号化の誤差方向への表現更新を限定的に写像した[`Predictive-error extrapolation hypothesis v1`](predictive_error_extrapolation_v1.md)として事前登録済みである。実験用contractは[`predictive_error_extrapolation_v1.json`](../../mark2/configs/predictive_error_extrapolation_v1.json)を使う。decision recordが固定する介入境界、単一独立変数、resource上限、fail-closed条件に従うvariant実装は後続作業であり、この事前登録自体には含まれない。

contractは次を結果取得前に固定する。

- `experiment_id`と`hypothesis_id`: 1〜80文字の安定した識別子
- `independent_variable`: 変更を許可する一つの識別子と説明
- `primary_metric`: `exact_match_accuracy`を増加させる方向
- `decision_rule`: 最小accuracy差、有意水準、one-sided exact paired testの識別子、variant 2 runの予測一致要件
- schema v2の`resource_budget`: same-commit baselineに対する追加peak allocated GPU memory上限と、baseline 2 runの平均生成時間に対する各variant runの倍率上限

schema v1は既存placeholder contractのvalidator、`check-experiment-contract`、runnerによるartifact bookkeepingに限って後方互換を維持する。controlled experimentのqualificationは`resource_budget`が必須のschema v2だけを受理し、v1 artifactは理由付きで不適格にする。未知・欠落key、不正な型やID、非有限数、0以下または範囲外の値は拒否される。特にbooleanを数値としては受理しない。まず作成したcontract単体を検査し、成功後に同じファイルをrunnerへ指定する。

```bash
python3 -m mark2.run check-experiment-contract \
  --experiment-contract mark2/configs/experiment_contract_example.json
python3 -m mark2.run check-experiment-contract \
  --experiment-contract mark2/configs/predictive_error_extrapolation_v1.json
python3 -m mark2.run run --backend mock --run-id experiment-bookkeeping \
  --experiment-contract mark2/configs/experiment_contract_example.json
```

指定時、runnerはbackend開始前に検証済み本体、canonical JSONのSHA-256、入力copyのファイル名を`manifest.json`へ保存し、run directoryへ`experiment_contract.json`をcopyする。保存copyを読み直して同じcanonical hashを計算すれば、本体・宣言hash・copyの対応を再検証できる。不正なcontractはrun directory作成前にnon-zeroで拒否される。`--experiment-contract`を指定しない既存baseline runのartifact形式は変わらない。

controlled experimentは「Issue #30のpreliminary baseline適格性確認 → Issue #62のvariant-capable実装 → その承認済み単一commit/source snapshotで介入無効のbaseline 2 runと介入有効のvariant 2 run → 4 artifactの適格性判定 → paired統計・三値判定」の順に進める。Issue #30のartifactは実機環境とbaseline基盤のpreliminary確認専用であり、controlled experimentの4 runへ流用しない。4 runすべてで同じschema v2実験用`--experiment-contract`を指定し、結果取得後に次を実行する。

```bash
python3 -m mark2.run qualify-experiment \
  artifacts/mark2/baseline-01 \
  artifacts/mark2/baseline-02 \
  artifacts/mark2/variant-01 \
  artifacts/mark2/variant-02 \
  --output artifacts/mark2/experiment-qualification.json
python3 -m mark2.run evaluate-experiment \
  artifacts/mark2/baseline-01 \
  artifacts/mark2/baseline-02 \
  artifacts/mark2/variant-01 \
  artifacts/mark2/variant-02 \
  --output artifacts/mark2/experiment-evaluation.json
```

位置引数はbaseline 2 run、variant 2 runの順である。`qualify-experiment`は各artifactに既存のrepository-measured検査を適用し、schema v2 contractの本体・canonical SHA-256・保存copy、全directory/run IDの一意性、4 runすべてのclean worktree evidenceとcommit/source同一性、完全なPython distribution inventoryを含む固定環境、variantの事前登録済み予測再現条件、評価contract・sample順・target・prompt/model/runtime条件を検査する。

resource gateは保存済みartifactだけを使う。生成時間は各runの全predictionにある`generation_seconds`の合計で、baseline 2 runの算術平均をreferenceとし、variant run 1と2をそれぞれ倍率上限と比較する。memoryはrun 1同士・run 2同士でGPU indexを対応させ、`gpu_peak_allocated_bytes`のvariant-minus-baselineが全indexで上限以下かを検査する。GPU配列長の不一致、baseline referenceが0秒、欠落・不正・非有限な実測値はfail closedとなる。上限ちょうどは合格する。

qualification reportの`source_evidence`と`resource_budget`には、4 runのcommit/source、schema version、contract上限、runごとの生成時間、baseline reference、各variant比、対応run/GPUごとのpeak値と差が残る。`eligible`は統計処理へ渡せるartifact集合であることだけを表す。1 checkでも不合格ならexit code 1となり、統計へ進めない。resourceまたはsource条件違反は実装・運用上の不適格であり、科学的な`regressed`ではない。条件変更、retry、offload、quantization、入力短縮、別hostへのfallbackは行わない。

`evaluate-experiment`も保存済みqualification reportを信用せず、指定された元artifactへ同じ適格性検査を毎回再実行する。不適格なら`qualification`に全checkを保持し、`comparisons`や`classification`を生成せずexit code 1となる。

適格な場合はbaseline run 1対variant run 1、run 2対run 2を別々のpaired evidenceとして扱う。各比較にsample数、双方の正解数・accuracy・符号付き差、both correct、both incorrect、variant only correct、baseline only correct、discordant pair数と改善・悪化それぞれのone-sided exact binomial p-valueを記録する。2 runを独立sampleとしてpoolしない。discordant pairが0なら両p-valueは1である。

最終`classification.result`はcontractの最小accuracy差と有意水準を両比較へ同じように適用する。両方が改善条件を満たす場合だけ`supported`、両方が悪化条件を満たす場合だけ`regressed`、方向・有意性・最小効果条件が一致しない場合を含む残りは`inconclusive`となる。適格な実験を規則どおり判定できた場合、3分類のどれでもexit code 0であり、非支持という科学的結果を実行障害とは扱わない。reportにはexperiment/hypothesis ID、contract hash、run ID、pair source、適用threshold、各比較値、classificationと理由が残る。

実機hostの承認済み条件は [`mark2/configs/qwen35_9b_l4_profile.json`](../../mark2/configs/qwen35_9b_l4_profile.json) に固定する。Python 3.10以上、`mark2/requirements.txt`のexact pin、CUDA/BF16、NVIDIA L4 1基、22,500 MiB以上のVRAM、開始時100 GiB以上の空き容量を要求する。実行時には別途、承認対象となったrepository commitの完全なSHAを渡す。

## 実行方法

Repositoryと固定target configの無料の事前検査:

```bash
python3 -m mark2.run check-config
python3 -m mark2.run check-experiment-contract
python3 -m mark2.instance --help
python3 -m mark2.instance check-session-client
python3 -m mark2.instance check-run-command
python3 -m unittest discover -s tests -v
python3 -m mark2.run run --backend mock --run-id mock-1
python3 -m mark2.run run --backend mock --run-id mock-2
python3 -m mark2.run compare artifacts/mark2/mock-1 artifacts/mark2/mock-2
```

`status`はread-onlyである。通常はEC2とSSMの両方を検証できなければnon-zeroになるが、検証済みEC2 stateが`stopped`かつ正常なSSM照会結果が0件の場合だけ成功し、`ssm.record_present: false`でrecord不在を明示する。

`check-run-command`はBoto3/Botocoreのimport、SSM client構築、固定region・target、Repository allowlist、timeoutを検査する。`SendCommand`、`GetCommandInvocation`を含むAWS APIは呼ばず、instanceを起動する前に実行する。SDK依存やclient構築に問題があればnon-zeroで停止する。この検査はRun Command transportだけを対象とし、AWS CLIを使い続けるEC2状態操作、SSM Online照会、Session Managerを置き換えない。

`check-session-client`はPATH上の`session-manager-plugin`をshellを介さず解決し、5秒のbounded timeoutで`--version`とAWS公式の引数なし単体検証を実行する。version `1.2.764.0`以上かつ公式成功messageと完全一致する場合だけ、version、minimum version、解決済み実行file、単体検証結果、`api_mutation: false`をJSONで返す。AWS APIやsessionは開始しない。plugin不在、旧version、timeout、不正出力ではprocess出力を表示せずnon-zeroで停止する。hostへの公式packageの署名検証・system installはIssue #82の責任であり、このRepository checkはpackageやPATHを変更しない。

```bash
python3 -m mark2.instance status
```

対象とpreliminary qualificationの目的を確認してから、次を実行する。confirmationは課金開始の誤操作を防ぐため固定instance IDと完全一致させる。`start`はEC2がrunningかつSSM Onlineになるまで最大10分だけ待つ。start要求直後にSSM recordがまだ掲載されていなくても、EC2が`pending`または`running`なら同じtimeout内でpollを継続するが、record不在を成功とは扱わない。

```bash
python3 -m mark2.instance check-session-client
python3 -m mark2.instance check-run-command
python3 -m mark2.instance start \
  --confirm-start i-0fb8c2572680019af
python3 -m mark2.instance run-command inventory
python3 -m mark2.instance session
```

`start`はconfirmationが固定instance IDと一致した後、EC2/SSMの参照や課金開始APIより先に同じSession Manager client checkを必須化する。`session`もtarget参照やsession開始より先に同じcheckを行う。`status`、`stop`、`run-command`、`check-run-command`はpluginに依存せず、特に通常stopによるcleanupを妨げない。

Run CommandはRepositoryに固定された`inventory`だけをBoto3/Botocore経由で受け付け、任意shell文字列をCLI引数から組み立てない。成功JSONの`command_result`にcommand ID、最終status、response code、stdout、stderrを、`managed_instance_provenance`に検証済み固定instance ID、SSM Agent version、platform type/name/versionを表示する。`InvocationDoesNotExist`だけをbounded pollingし、その他のAPI/credential/timeout/不正応答、AgentVersionの欠落・空文字・不正型、または全体の15分timeoutでnon-zeroになる。session開始失敗時もSSHへfallbackしない。Issue #30の実機baseline再試行はこのtransport修正には含まず、原因を反映した別Issueで行う。

inventoryが承認済みprofileと一致した後、Python 3.10以上の隔離環境と `mark2/requirements.txt` の固定依存を使う。承認されたcommit SHAを記録し、modelまたはdatasetを取得する前にhost preflightを実行する。

```bash
EXPECTED_COMMIT=<承認された40文字のcommit SHA>
python3 -m mark2.run preflight \
  --expected-commit "$EXPECTED_COMMIT" \
  --run-id baseline-preflight
```

preflightは各条件の期待値、実測値、合否、理由に加え、全installed Python distributionのinventory、validated lockのcanonical SHA-256、lockから導出した期待inventory、追加・欠落・version差を`artifacts/mark2/baseline-preflight/preflight.json`へ保存する。全条件合格時だけexit code 0となる。失敗時もartifactは残り、同じrun IDでは上書きしない。CPU-only host、lock外distribution、locked distributionの欠落またはversion差がある場合は、model/dataset取得前にnon-zeroで停止する。

preflightのJSONが合格であることを確認してから、同じcommit・machineで実機runを2回行う。本実行もdownload前に同じgateを再評価するため、承認commitを各runへ渡す。

```bash
python3 -m mark2.run run --backend transformers \
  --expected-commit "$EXPECTED_COMMIT" --run-id baseline-01
python3 -m mark2.run run --backend transformers \
  --expected-commit "$EXPECTED_COMMIT" --run-id baseline-02
python3 -m mark2.run compare \
  artifacts/mark2/baseline-01 \
  artifacts/mark2/baseline-02 \
  --output artifacts/mark2/reproducibility.json
python3 -m mark2.run qualify \
  artifacts/mark2/baseline-01 \
  artifacts/mark2/baseline-02 \
  --output artifacts/mark2/baseline-qualification.json
```

`compare`はmockを含むoffline bookkeeping向けの再現性比較であり、実機baselineの採用判定ではない。実機2 run後は必ず`qualify`を実行する。`qualify`は各runの分類・preflight・contract・source・dataset selection・prediction・metric・model artifact、保存lock pairの再検証、lock SHA-256宣言、lock期待inventoryとmanifest/preflight実測inventoryの完全一致、および2 run間のrun ID、commit、tracked・staged・non-ignored untracked entryのないclean worktree、direct dependency・GPU条件、各hash、予測、accuracy差を検査する。全checkの名前、期待値、実測値、理由、合否と総合`eligible`判定をJSONへ保存し、1件でも不合格ならnon-zeroで終了する。mock-only、unverified、非transformers artifact、または両runに共通する未承認distribution差もここで拒否される。

`baseline-qualification.json`の`eligible`がtrueであることを確認し、実機runのartifact path、commit、accuracy、同JSONをIssue #30へ記録する。falseの場合は不合格checkの`reason`を記録して停止し、artifactをbaselineとして採用しない。

次の場合は条件を変更せずpreliminary qualificationを失敗として終了し、logとartifactを回収して通常stopする。

- 固定profileのregion/AZ、GPU、構成と異なる
- revision、依存、実行commitが固定値と異なる
- CUDA/BF16が使えない、単一L4に収まらない、offloadまたはOOMが発生する
- disk空きが開始時100 GB未満、download後50 GB未満
- unit test、mock比較、1回目runが失敗する
- 外部の4時間強制停止が作動する、または完了前に作動する見込みとなる

artifactはguest上の`artifacts/mark2/`でmanifestとhashを確認し、SSM session経由の承認済み転送方法で開発hostへ回収する。回収後に双方で`sha256sum`を計算し、一致を確認してからguest側copyの扱いを決める。command文字列へcredentialやsecretを含めず、stdout/stderrにも保存しない。

終了時は必ず次を実行する。`stop`は通常停止だけを要求して最大10分待つ。停止後にSSM recordが一覧から消えても、固定targetのEC2 `stopped`が検証できれば停止成功となる。`status`で`stopped`を確認できなければ、別操作で回復を試みずHumanへtargetと失敗段階を報告する。

```bash
python3 -m mark2.instance stop
python3 -m mark2.instance status
```

実時間、概算額、run ID、artifact hash、停止確認時刻を対象Issueへ記録する。instanceやEBSは削除せず、次のqualificationまたはexperiment sessionまでstoppedで維持する。

## 現在の結果

- 設定検査・mock実行・artifact分離・失敗記録・再現比較: 自動テスト済み
- Qwen3.5-9Bのprimary baseline採用: **Human承認済み**（PR #31）
- 固定GPU EC2のread-only inventory: **一部確認済み**（権限不足項目とguest情報は未検証）
- Qwen3.5-9B実機run: **未実行**
- L4 24 GBでのload、所要時間、peak memory、独立2 runの一致: **未検証**

## 一次情報

- [Pinned Qwen3.5-9B repository](https://huggingface.co/Qwen/Qwen3.5-9B/tree/c202236235762e1c871ad0ccb60c8ee5ba337b9a)
- [Pinned Qwen3.5-9B model card](https://huggingface.co/Qwen/Qwen3.5-9B/blob/c202236235762e1c871ad0ccb60c8ee5ba337b9a/README.md)
- [Pinned MMLU dataset](https://huggingface.co/datasets/cais/mmlu/tree/c30699e8356da336a370243923dbaf21066bb9fe)
- [Amazon EC2 G6 instances](https://aws.amazon.com/ec2/instance-types/g6/)
- [Amazon EC2 accelerated instance specifications](https://docs.aws.amazon.com/ec2/latest/instancetypes/ac.html)
- [Amazon EC2 On-Demand pricing](https://aws.amazon.com/ec2/pricing/on-demand/)
- [AWS Price List Bulk API: EC2 Tokyo](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonEC2/current/ap-northeast-1/index.csv)
- [Amazon EBS pricing](https://aws.amazon.com/ebs/pricing/)
- [Amazon VPC pricing](https://aws.amazon.com/vpc/pricing/)
- [AWS Pricing Calculator](https://calculator.aws/)
