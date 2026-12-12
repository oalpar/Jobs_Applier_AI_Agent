# Security

## Report a problem privately

Do not open a public issue or a pull request for a security problem. Report it privately with GitHub's private vulnerability reporting:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**. Direct link: https://github.com/feder-cr/Jobs_Applier_AI_Agent/security/advisories/new

Say what you found, how to reproduce it, and what you think a person could lose. Do not include a real person's CV, e-mail or sign-in, or a working API key. Replace them with invented ones.

No response time is promised. The report stays private until it is fixed or until you and the maintainer agree on what to publish.

## What matters most here

AIHawk reads job pages written by strangers, fills their forms, and sends applications for a person. The problems that matter most are these:

1. **A posting's page steering the model.** The page's text, scripts and hidden fields reach the model as the content of tool results. Anything that lets a page make the model fill something the person did not give, click a control outside the form, or visit a site the plugin does not name is a serious problem.
2. **Sending without the person's yes.** The model is told to leave the send to AIHawk, which clicks after the person selects the jobs and presses `a` and Enter. Nothing checks the model's own calls, so a way to make it send more often than that matters most.
3. **Reading mail.** The mail plugins (`gmail.md`, `outlook.md`) tell the model to read only: a code or a link from the site the person applied to, received in the last few minutes. That is an instruction, not a guarantee, and nothing in the code holds it to that.
4. **Keys and sign-ins.** See below.

## Where keys and sign-ins are kept

- The provider key comes from the configured `key_env` environment variable (`ORCAROUTER_API_KEY` by default, `KIMI_API_KEY` for Kimi Code), or from a file named `key` in the AIHawk folder. It is removed from the browser subprocess environment.
- The AIHawk folder is `~/.aihawk`. It also holds the CV, the answers and the account password (sealed: encrypted in the `answers` table of `data/jobs.db` with a key in `data/secret.key`, so the two files together open it and either alone does not), the job data, what was sent (`applied.csv` and `data/proofs/`) and the browser profile (`browser-profile/`), which keeps the person's sign-ins.
- Do not paste a key, a browser profile or a folder from the AIHawk folder into an issue or a pull request.

## Known and accepted

- **Nothing checks what the model does in the browser.** It is told not to send and to stay on the form, and a click, Enter, a script or a visit elsewhere goes through. It can send a form before the person's yes or half filled, and a page that addresses it could try to steer it. Report a case where that happens.
- **Missing answers are blocked by instruction, not a field-level validator.** The model is told to fill required fields only from the CV and answers, leave optional unknowns empty, and report any required unknown answer or unmatched list choice as `missing_info`. It must not substitute plausible values, closest options or assumed consent. The model could still disobey, so inspect its field summary and proof.
- **The mail plugins read the mailbox that the browser is signed into.** That is how a code or a link is taken from the mail. It is limited by the instructions in those plugins, not enforced by the browser or by the code.
- **A captcha or a sign-in is not bypassed.** The model reports the form as blocked, and the person deals with it.
- **The model is a third-party service.** Everything sent to it, including the CV and what the pages say, leaves the machine for the configured provider (OrcaRouter or Kimi Code) and its model infrastructure. The model's output is not trusted: the person selects, and the send is checked by AIHawk.

## Before you send

- **It goes out in your name after the batch's one yes.** Unknown required answers are supposed to stop the form rather than be invented, including salary and right to work. This is a model instruction, not a deterministic check of every value; review the first run carefully. Some sites do not allow automated submission.
- **Nothing checks the model in the browser.** It could send early or half filled: [SECURITY.md](SECURITY.md).
- **Your data.** Your CV and the pages go to the configured provider (OrcaRouter or Kimi Code) and its model infrastructure. The rest stays in the configured AIHawk workspace.
- **Downloads.** About 0.7 GB of jobs at the first start (the last 15 days; the whole database, 60 days, is about 2 GB) and a browser of about 430 MB (the first application brings it).
- **The job data is not ours.** Some sources state no licence, and one asks not to be republished: [every source](docs/data-sources.md).
