"use strict";

const net = require("node:net");
const fs = require("node:fs");
const vscode = require("vscode");

function activate(context) {
    const output = vscode.window.createOutputChannel("CodeFlow Editor Bridge");
    context.subscriptions.push(output);
    const config = vscode.workspace.getConfiguration("codeflow");
    const logPath = process.env.CODEFLOW_BRIDGE_LOG || config.get("editorBridgeLog");
    const log = (message) => {
        const line = `${new Date().toISOString()} ${message}\n`;
        output.appendLine(message);
        if (logPath) {
            try {
                fs.appendFileSync(logPath, line, "utf8");
            } catch (error) {
                output.appendLine(`Could not write bridge log ${logPath}: ${error.message}`);
            }
        }
    };
    const environmentPort = Number(process.env.CODEFLOW_BRIDGE_PORT);
    const port = Number.isInteger(environmentPort) && environmentPort > 0
        ? environmentPort
        : config.get("editorBridgePort");
    const token = process.env.CODEFLOW_BRIDGE_TOKEN
        || config.get("editorBridgeToken");
    log(
        `Extension activated for ${vscode.workspace.workspaceFolders?.[0]?.uri.fsPath ?? "no workspace"}; ` +
        `bridge port ${Number.isInteger(port) ? port : "invalid"}.`
    );
    if (!Number.isInteger(port) || port < 1 || port > 65535 || typeof token !== "string" || !token) {
        log("Bridge settings are missing or invalid; connection was not attempted.");
        return;
    }

    let socket;
    let receiveBuffer = "";
    let disposed = false;
    let reconnectTimer;
    let reconnectAttempts = 0;
    let stateRequestCount = 0;
    let lastLoggedPath;

    const connect = () => {
        if (disposed) {
            return;
        }
        log(`Connecting to CodeFlow bridge at 127.0.0.1:${port}.`);
        socket = net.createConnection({ host: "127.0.0.1", port });
        socket.setNoDelay(true);
        receiveBuffer = "";
        socket.setEncoding("utf8");
        socket.on("connect", () => {
            log("Bridge socket connected; sending authenticated hello.");
            send({ type: "hello", token });
        });
        socket.on("data", (chunk) => {
            receiveBuffer += chunk;
            let newline = receiveBuffer.indexOf("\n");
            while (newline >= 0) {
                const line = receiveBuffer.slice(0, newline);
                receiveBuffer = receiveBuffer.slice(newline + 1);
                handleMessage(line);
                newline = receiveBuffer.indexOf("\n");
            }
        });
        socket.on("error", (error) => {
            log(`Bridge connection error: ${error.message}`);
        });
        socket.on("close", () => {
            if (disposed) {
                log("Bridge socket closed after shutdown.");
                return;
            }
            log(`Bridge socket closed; reconnect attempt ${reconnectAttempts + 1}.`);
            if (reconnectAttempts < 40) {
                reconnectAttempts += 1;
                log(`Bridge disconnected; reconnecting (${reconnectAttempts}/40).`);
                reconnectTimer = setTimeout(connect, 500);
            } else {
                log("Bridge reconnect limit reached; typing is disabled.");
            }
        });
    };

    const send = (message) => {
        if (socket && !socket.destroyed) {
            socket.write(`${JSON.stringify(message)}\n`);
        }
    };

    const state = (requestId) => {
        stateRequestCount += 1;
        const editor = vscode.window.activeTextEditor;
        if (!editor || editor.document.uri.scheme !== "file") {
            send({
                id: requestId,
                token,
                path: null,
                text: "",
                cursorOffset: null
            });
            if (lastLoggedPath !== null || stateRequestCount === 1 || stateRequestCount % 100 === 0) {
                lastLoggedPath = null;
                log(`Editor state request ${requestId} (#${stateRequestCount}) returned no active file editor.`);
            }
            return;
        }
        const activePath = editor.document.uri.fsPath;
        const text = editor.document.getText();
        const topLine = editor.visibleRanges && editor.visibleRanges.length > 0
            ? editor.visibleRanges[0].start.line
            : 0;
        send({
            id: requestId,
            token,
            path: activePath,
            text,
            cursorOffset: editor.document.offsetAt(editor.selection.active),
            topLine
        });
        if (activePath !== lastLoggedPath || stateRequestCount === 1 || stateRequestCount % 100 === 0) {
            lastLoggedPath = activePath;
            log(
                `Editor state request ${requestId} (#${stateRequestCount}) returned ${text.length} ` +
                `characters from ${activePath}.`
            );
        }
    };

    const openFile = (requestId, targetPath, line, character, topLine) => {
        if (typeof targetPath !== "string" || !targetPath) {
            send({
                id: requestId,
                token,
                error: "Open request did not provide a destination path."
            });
            return;
        }
        log(`Opening destination editor via bridge request ${requestId}: ${targetPath}.`);
        const uri = vscode.Uri.file(targetPath);
        vscode.workspace.openTextDocument(uri).then(
            (doc) => vscode.window.showTextDocument(doc, {
                viewColumn: vscode.ViewColumn.One,
                preview: false,
                preserveFocus: false
            })
        ).then(
            (editor) => {
                if (editor && Number.isInteger(line) && Number.isInteger(character) && line >= 0 && character >= 0) {
                    const pos = new vscode.Position(line, character);
                    editor.selection = new vscode.Selection(pos, pos);
                    const revealLine = Number.isInteger(topLine) && topLine >= 0 ? topLine : line;
                    editor.revealRange(
                        new vscode.Range(revealLine, 0, revealLine, 0),
                        vscode.TextEditorRevealType.AtTop
                    );
                }
                send({ id: requestId, token, ok: true });
            },
            (error) => {
                log(`Open request ${requestId} failed: ${error.stack || error.message}`);
                send({
                    id: requestId,
                    token,
                    error: `Could not open destination file in VS Code: ${error.message}`
                });
            }
        );
    };

    const handleMessage = (line) => {
        let message;
        try {
            message = JSON.parse(line);
        } catch (error) {
            log(`Invalid bridge message: ${error.message}`);
            socket.destroy();
            return;
        }
        if (!message || typeof message !== "object") {
            log("Rejected a non-object bridge message.");
            socket.destroy();
            return;
        }
        if (message.type === "shutdown" && message.token === token) {
            send({ type: "shutdownAck", token });
            disposed = true;
            clearTimeout(reconnectTimer);
            socket.end();
            return;
        }
        if (message.type === "ready" && message.token === token) {
            reconnectAttempts = 0;
            log("Bridge authentication completed.");
            return;
        }
        if (
            message.type !== "request" ||
            message.token !== token ||
            typeof message.id !== "string" ||
            (message.method !== "state" && message.method !== "open")
        ) {
            log("Rejected an invalid or unauthenticated bridge request.");
            socket.destroy();
            return;
        }
        try {
            if (message.method === "open") {
                openFile(message.id, message.path, message.line, message.character, message.topLine);
            } else {
                state(message.id);
            }
        } catch (error) {
            log(`Editor ${message.method} request ${message.id} failed: ${error.stack || error.message}`);
            send({
                id: message.id,
                token,
                error: `Could not process VS Code editor ${message.method} request: ${error.message}`
            });
        }
    };

    context.subscriptions.push({
        dispose() {
            disposed = true;
            clearTimeout(reconnectTimer);
            if (socket) {
                socket.destroy();
            }
        }
    });
    connect();
}

function deactivate() {}

module.exports = { activate, deactivate };
