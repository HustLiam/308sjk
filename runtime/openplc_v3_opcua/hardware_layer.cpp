// OpenPLC v3 hardware layer for a dedicated loopback RobotCell test runtime.
#include "ladder.h"
#include <open62541/client_config_default.h>
#include <open62541/client_highlevel.h>

#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <mutex>
#include <set>
#include <sstream>
#include <string>
#include <thread>
#include <utility>
#include <vector>

namespace {
using Clock = std::chrono::steady_clock;
using Milliseconds = std::chrono::milliseconds;

struct Point {
    int word;
    std::string node;
};

struct Binding {
    std::string endpoint, namespaceUri;
    int linkValid = -1;
    std::vector<Point> input, output;
};

Binding binding;
std::mutex imageMutex;
std::condition_variable wakeWorker;
std::atomic<bool> running(false);
std::thread worker;
std::vector<UA_Int16> inputImage, outputImage;
bool outputReady = false;
int successfulExchanges = 0;
Clock::time_point lastExchange;
const Milliseconds exchangePeriod(25);
const Milliseconds maxInputAge(300);
constexpr size_t maxMappedPoints = 256;

bool isLoopbackEndpoint(const std::string &endpoint) {
    const std::string prefix = "opc.tcp://127.0.0.1:";
    if (endpoint.compare(0, prefix.size(), prefix) != 0) return false;
    const std::string port = endpoint.substr(prefix.size(), endpoint.find('/', prefix.size()) - prefix.size());
    if (port.empty() || port.size() > 5 || port.find_first_not_of("0123456789") != std::string::npos) return false;
    const int value = std::stoi(port);
    return value > 0 && value <= 65535;
}

bool readBinding(Binding &next) {
    std::ifstream file("robotcell_opcua.conf");
    std::set<int> words;
    std::set<std::string> nodes;
    std::string line;
    while (std::getline(file, line)) {
        std::istringstream fields(line);
        std::string key, extra;
        if (!(fields >> key)) continue;
        if (key == "endpoint" && next.endpoint.empty()) {
            if (!(fields >> next.endpoint)) return false;
        } else if (key == "namespace" && next.namespaceUri.empty()) {
            if (!(fields >> next.namespaceUri)) return false;
        } else if (key == "link_valid" && next.linkValid == -1) {
            if (!(fields >> next.linkValid) || !words.insert(next.linkValid).second) return false;
        } else if (key == "input" || key == "output") {
            Point point;
            if (!(fields >> point.word >> point.node) || !words.insert(point.word).second ||
                !nodes.insert(point.node).second || nodes.size() > maxMappedPoints ||
                (point.node.compare(0, 3, "io/") != 0 && point.node.compare(0, 8, "control/") != 0))
                return false;
            (key == "input" ? next.input : next.output).push_back(point);
        } else {
            return false;
        }
        if (fields >> extra) return false;
    }
    if (!isLoopbackEndpoint(next.endpoint) || next.namespaceUri.empty() || next.linkValid < 0 || next.input.empty() ||
        next.output.empty() || next.output.back().node != "control/output_sequence")
        return false;
    // glueVars() establishes the actual program variables before this layer starts.
    for (int word : words) {
        if (word < 0 || word >= BUFFER_SIZE || int_output[word] == nullptr) return false;
    }
    return true;
}

UA_StatusCode readInputs(UA_Client *client, UA_UInt16 ns, std::vector<UA_Int16> &values) {
    UA_ReadRequest request;
    UA_ReadRequest_init(&request);
    request.nodesToReadSize = binding.input.size();
    request.nodesToRead = static_cast<UA_ReadValueId *>(
        UA_Array_new(request.nodesToReadSize, &UA_TYPES[UA_TYPES_READVALUEID]));
    if (!request.nodesToRead) return UA_STATUSCODE_BADOUTOFMEMORY;
    for (size_t i = 0; i < request.nodesToReadSize; ++i) {
        request.nodesToRead[i].nodeId = UA_NODEID_STRING_ALLOC(ns, binding.input[i].node.c_str());
        request.nodesToRead[i].attributeId = UA_ATTRIBUTEID_VALUE;
    }
    UA_ReadResponse response = UA_Client_Service_read(client, request);
    UA_ReadRequest_clear(&request);
    UA_StatusCode status = response.responseHeader.serviceResult;
    if (status == UA_STATUSCODE_GOOD && response.resultsSize != values.size())
        status = UA_STATUSCODE_BADUNEXPECTEDERROR;
    for (size_t i = 0; status == UA_STATUSCODE_GOOD && i < response.resultsSize; ++i) {
        const UA_DataValue &result = response.results[i];
        status = result.status;
        if (status == UA_STATUSCODE_GOOD) {
            if (!result.hasValue || !UA_Variant_hasScalarType(&result.value, &UA_TYPES[UA_TYPES_INT16]))
                status = UA_STATUSCODE_BADTYPEMISMATCH;
            else
                values[i] = *static_cast<const UA_Int16 *>(result.value.data);
        }
    }
    UA_ReadResponse_clear(&response);
    return status;
}

UA_StatusCode writeOutputs(UA_Client *client, UA_UInt16 ns, const std::vector<UA_Int16> &values) {
    UA_WriteRequest request;
    UA_WriteRequest_init(&request);
    request.nodesToWriteSize = binding.output.size();
    request.nodesToWrite = static_cast<UA_WriteValue *>(
        UA_Array_new(request.nodesToWriteSize, &UA_TYPES[UA_TYPES_WRITEVALUE]));
    if (!request.nodesToWrite) return UA_STATUSCODE_BADOUTOFMEMORY;
    UA_StatusCode status = UA_STATUSCODE_GOOD;
    for (size_t i = 0; status == UA_STATUSCODE_GOOD && i < request.nodesToWriteSize; ++i) {
        UA_WriteValue &item = request.nodesToWrite[i];
        item.nodeId = UA_NODEID_STRING_ALLOC(ns, binding.output[i].node.c_str());
        item.attributeId = UA_ATTRIBUTEID_VALUE;
        item.value.hasValue = true;
        status = UA_Variant_setScalarCopy(&item.value.value, &values[i], &UA_TYPES[UA_TYPES_INT16]);
    }
    if (status == UA_STATUSCODE_GOOD) {
        UA_WriteResponse response = UA_Client_Service_write(client, request);
        status = response.responseHeader.serviceResult;
        if (status == UA_STATUSCODE_GOOD && response.resultsSize != values.size())
            status = UA_STATUSCODE_BADUNEXPECTEDERROR;
        for (size_t i = 0; status == UA_STATUSCODE_GOOD && i < response.resultsSize; ++i)
            status = response.results[i];
        UA_WriteResponse_clear(&response);
    }
    UA_WriteRequest_clear(&request);
    return status;
}

void sessionState(UA_Client *, UA_SecureChannelState, UA_SessionState session, UA_StatusCode status) {
    if (session != UA_SESSIONSTATE_ACTIVATED || status != UA_STATUSCODE_GOOD) {
        std::lock_guard<std::mutex> lock(imageMutex);
        successfulExchanges = 0;
    }
}

void exchange() {
    std::vector<UA_Int16> feedback(binding.input.size()), commands(binding.output.size());
    UA_StatusCode previousStatus = UA_STATUSCODE_GOOD;
    while (running.load()) {
        UA_Client *client = UA_Client_new();
        if (!client) break;
        UA_ClientConfig *config = UA_Client_getConfig(client);
        config->timeout = 250;
        config->stateCallback = sessionState;
        UA_StatusCode status = UA_Client_connect(client, binding.endpoint.c_str());
        UA_UInt16 ns = 0;
        if (status == UA_STATUSCODE_GOOD) {
            UA_String uri = UA_STRING_ALLOC(binding.namespaceUri.c_str());
            status = UA_Client_NamespaceGetIndex(client, &uri, &ns);
            UA_String_clear(&uri);
        }
        while (running.load() && status == UA_STATUSCODE_GOOD) {
            auto nextCycle = Clock::now() + exchangePeriod;
            {
                std::unique_lock<std::mutex> lock(imageMutex);
                wakeWorker.wait(lock, [] { return !running.load() || outputReady; });
                if (!running.load()) break;
                commands = outputImage;
            }
            status = readInputs(client, ns, feedback);
            if (status == UA_STATUSCODE_GOOD) status = writeOutputs(client, ns, commands);
            if (status == UA_STATUSCODE_GOOD) {
                std::unique_lock<std::mutex> lock(imageMutex);
                inputImage.swap(feedback);
                auto now = Clock::now();
                if (now - lastExchange > maxInputAge) successfulExchanges = 0;
                lastExchange = now;
                if (successfulExchanges < 2 && ++successfulExchanges == 2)
                    std::fprintf(stderr, "RobotCell OPC UA client active: %s (%zu in, %zu out)\n",
                                 binding.endpoint.c_str(), binding.input.size(), binding.output.size());
                previousStatus = status;
                wakeWorker.wait_until(lock, nextCycle, [] { return !running.load(); });
            }
        }
        {
            std::lock_guard<std::mutex> lock(imageMutex);
            successfulExchanges = 0;
        }
        UA_Client_delete(client);
        if (running.load() && previousStatus != status) {
            std::fprintf(stderr, "RobotCell OPC UA client unavailable: 0x%08x\n", status);
            previousStatus = status;
        }
        std::unique_lock<std::mutex> lock(imageMutex);
        wakeWorker.wait_for(lock, maxInputAge, [] { return !running.load(); });
    }
}
} // namespace

void initializeHardware() {
    Binding next;
    if (!readBinding(next)) {
        std::fprintf(stderr, "RobotCell OPC UA configuration missing, invalid or not bound to the PLC program\n");
        return;
    }
    binding = std::move(next);
    inputImage.resize(binding.input.size());
    outputImage.resize(binding.output.size());
    running = true;
    worker = std::thread(exchange);
}

void updateBuffersIn() {
    if (!running.load()) return;
    std::lock_guard<std::mutex> lock(imageMutex);
    bool fresh = successfulExchanges == 2 && Clock::now() - lastExchange <= maxInputAge;
    pthread_mutex_lock(&bufferLock);
    if (fresh) {
        for (size_t i = 0; i < binding.input.size(); ++i)
            *int_output[binding.input[i].word] = static_cast<IEC_UINT>(inputImage[i]);
    }
    *int_output[binding.linkValid] = fresh ? 1 : 0;
    pthread_mutex_unlock(&bufferLock);
}

void updateBuffersOut() {
    if (!running.load()) return;
    std::lock_guard<std::mutex> lock(imageMutex);
    pthread_mutex_lock(&bufferLock);
    for (size_t i = 0; i < binding.output.size(); ++i) {
        // Identity words and signed PLC INT values share the same wire bits.
        static_assert(sizeof(IEC_UINT) == sizeof(UA_Int16), "expected 16-bit PLC words");
        std::memcpy(&outputImage[i], int_output[binding.output[i].word], sizeof(UA_Int16));
    }
    pthread_mutex_unlock(&bufferLock);
    outputReady = true;
    wakeWorker.notify_one();
}

void finalizeHardware() {
    running = false;
    wakeWorker.notify_all();
    if (worker.joinable()) worker.join();
}
