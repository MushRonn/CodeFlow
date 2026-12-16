"use strict";

const net = require("node:net");
const vscode = require("vscode");

function activate(context) {
    const config = vscode.workspace.getConfiguration("codeflow");
    const port = config.get("editorBridgePort");
    const token = config.get("editorBridgeToken");
    if (!Number.isInteger(port) || port < 1 || port > 65535 || typeof token !== "string" || !token) {
        return;
    }

    let socket;
    let receiveBuffer = "";
    let disposed = false;
    let reconnectTimer;
    let reconnectAttempts = 0;
    const output = vscode.window.createOutputChannel("CodeFlow Editor Bridge");
    context.subscriptions.push(output);

    const connect = () => {
        if (disposed) {
            return;
        }
        socket = net.createConnection({ host: "127.0.0.1", port });
        receiveBuffer = "";
        socket.setEncoding("utf8");
        socket.on("connect", () => {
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
            output.appendLine(`Bridge connection error: ${error.message}`);
        });
        socket.on("close", () => {
            if (!disposed && reconnectAttempts < 40) {
                reconnectAttempts += 1;
                output.appendLine(
                    `Bridge disconnected; reconnecting (${reconnectAttempts}/40).`
                );
                reconnectTimer = setTimeout(connect, 500);
            } else if (!disposed) {
                output.appendLine("Bridge reconnect limit reached; typing is disabled.");
            }
        });
    };

    const send = (message) => {
        if (socket && !socket.destroyed) {
            socket.write(`${JSON.stringify(message)}\n`);
        }
    };

    const state = (requestId) => {
        const editor = vscode.window.activeTextEditor;
        if (!editor || editor.document.uri.scheme !== "file") {
            send({
                id: requestId,
                token,
                path: null,
                text: "",
                cursorOffset: null
            });
            return;
        }
        const text = editor.document.getText();
        send({
            id: requestId,
            token,
            path: editor.document.uri.fsPath,
            text,
            cursorOffset: editor.document.offsetAt(editor.selection.active)
        });
    };

    const handleMessage = (line) => {
        let message;
        try {
            message = JSON.parse(line);
        } catch (error) {
            output.appendLine(`Invalid bridge message: ${error.message}`);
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
            return;
        }
        if (
            message.type !== "request" ||
            message.method !== "state" ||
            message.token !== token ||
            typeof message.id !== "string"
        ) {
            socket.destroy();
            return;
        }
        state(message.id);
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
