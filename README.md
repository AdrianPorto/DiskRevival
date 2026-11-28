# DiskRevival
Recuperador de arquivos para Windows: varre discos com defeito ou RAW em modo somente leitura e recupera fotos, documentos, músicas, vídeos e projetos do REAPER

## Recursos
- Tema escuro
- Notificações e histórico de ações
- Progresso com MB lidos, MB restantes, velocidade e tempo
- Estado dos arquivos: Íntegro, Corrompido, Incompleto ou Não verificado
- Seleção rápida de músicas e projetos do REAPER
- Aviso de nova versão (requer o endereço de atualização configurado)

## Formatos
| Categoria | Formatos |
|---|---|
| REAPER | RPP |
| Áudio | MP3, WAV, RF64, AIFF, OGG, WMA, M4A |
| Vídeo | MP4, MOV, AVI, 3GP |
| Imagem | JPG, PNG, BMP, WEBP, HEIC |
| Documentos e compactados | PDF, DOCX, XLSX, PPTX, ZIP |

## Como usar
1. Instale o [Python 3](https://www.python.org/downloads/) com a opção tcl/tk.
2. Baixe o `recuperador.py` para um disco saudável.
3. Execute `py recuperador.py` e aceite a permissão de administrador.
4. Escolha o disco com defeito e clique em **Varrer**.
5. Selecione os arquivos e salve-os em **outro disco físico**.

## Limitações
- Não recupera os nomes originais das pastas e, na maioria dos casos, dos arquivos.
- Não conserta arquivos corrompidos.
- Arquivos fragmentados podem sair incompletos ou danificados.
- "Íntegro" indica apenas que o arquivo passou em uma verificação básica.
- Projetos do REAPER podem abrir com itens offline.
- Versão inicial: teste primeiro em um pen drive sem dados importantes.

## Aviso
Não formate nem grave nada no disco com defeito. Se ele fizer cliques ou ruídos de raspagem, desligue-o e procure um serviço de recuperação de dados. Use por sua conta e risco.
